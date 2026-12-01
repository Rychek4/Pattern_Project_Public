"""
Track A, Phase 5 — PromptBuilder orchestration, cache breakpoints,
per-source presence matrix, and IntentionSource next_session delivery
(BUG-13 pin).

Headless: no LLM, no network, no embedding model. Builder tests use small
fake ContextSource subclasses; the SemanticMemorySource tests patch the
module-level get_vector_store binding; the IntentionSource tests run on a
real fresh_db (intentions table).
"""

from tests.conftest import evict_core_stubs

evict_core_stubs()

from datetime import datetime  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

import config  # noqa: E402
from prompt_builder.builder import (  # noqa: E402
    AssembledPrompt,
    PromptBuilder,
    create_default_builder,
)
from prompt_builder.sources.base import ContextBlock, ContextSource  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeSource(ContextSource):
    """Minimal configurable source for builder-orchestration tests."""

    def __init__(self, name, priority, content=None, fn=None, init_ok=True,
                 init_raises=False):
        self._name = name
        self._priority = priority
        self._content = content
        self._fn = fn
        self._init_ok = init_ok
        self._init_raises = init_raises

    @property
    def source_name(self):
        return self._name

    @property
    def priority(self):
        return self._priority

    def initialize(self):
        if self._init_raises:
            raise RuntimeError("init boom")
        return self._init_ok

    def get_context(self, user_input, session_context):
        if self._fn is not None:
            return self._fn(user_input, session_context)
        if self._content is None:
            return None
        return ContextBlock(
            source_name=self._name,
            content=self._content,
            priority=self._priority,
        )


def block(name, priority, content=None):
    return ContextBlock(
        source_name=name,
        content=content if content is not None else f"[{name}]",
        priority=priority,
    )


BP = config.PROMPT_CACHE_BREAKPOINT


# ---------------------------------------------------------------------------
# Builder orchestration
# ---------------------------------------------------------------------------

def test_sources_gathered_in_priority_order():
    builder = PromptBuilder()
    # Register deliberately out of order.
    assert builder.register_source(FakeSource("late", 60, "L"))
    assert builder.register_source(FakeSource("early", 5, "E"))
    assert builder.register_source(FakeSource("mid", 30, "M"))

    assert builder.list_sources() == ["early", "mid", "late"]

    assembled = builder.build("hi")
    assert [b.source_name for b in assembled.context_blocks] == [
        "early", "mid", "late"
    ]


def test_priority_tie_resolved_by_registration_order():
    # Same priority (the real tie: CoreMemory=10 vs MemorySelfModel=10) —
    # list.sort is stable, so first-registered wins.
    builder = PromptBuilder()
    builder.register_source(FakeSource("first", 10, "A"))
    builder.register_source(FakeSource("second", 10, "B"))

    assert builder.list_sources() == ["first", "second"]

    assembled = builder.build("hi")
    assert [b.source_name for b in assembled.context_blocks] == [
        "first", "second"
    ]
    # full_system_prompt re-sorts with a stable sort: order preserved.
    text = assembled.full_system_prompt
    assert text.index("A") < text.index("B")


def test_source_exception_drops_only_that_block():
    def boom(user_input, session_context):
        raise RuntimeError("source blew up")

    builder = PromptBuilder()
    builder.register_source(FakeSource("ok_early", 10, "EARLY"))
    builder.register_source(FakeSource("broken", 20, fn=boom))
    builder.register_source(FakeSource("ok_late", 30, "LATE"))

    assembled = builder.build("hi")  # must not raise
    names = [b.source_name for b in assembled.context_blocks]
    assert names == ["ok_early", "ok_late"]


def test_failed_or_raising_initialize_is_not_registered():
    builder = PromptBuilder()
    assert builder.register_source(FakeSource("bad_init", 10, "X", init_ok=False)) is False
    assert builder.register_source(FakeSource("raise_init", 10, "X", init_raises=True)) is False
    assert builder.register_source(FakeSource("good", 10, "G")) is True
    assert builder.list_sources() == ["good"]


def test_empty_content_blocks_are_dropped():
    builder = PromptBuilder()
    builder.register_source(FakeSource("empty", 10, ""))
    builder.register_source(FakeSource("none", 20))  # returns None
    builder.register_source(FakeSource("real", 30, "REAL"))

    assembled = builder.build("hi")
    assert [b.source_name for b in assembled.context_blocks] == ["real"]


def test_session_context_handoff_between_sources():
    def writer(user_input, session_context):
        session_context["handoff_key"] = "handoff_value"
        return ContextBlock("writer", "W", 10)

    def reader(user_input, session_context):
        return ContextBlock(
            "reader", f"saw={session_context.get('handoff_key')}", 20
        )

    builder = PromptBuilder()
    builder.register_source(FakeSource("writer", 10, fn=writer))
    builder.register_source(FakeSource("reader", 20, fn=reader))

    original = {"seed": 1}
    assembled = builder.build("hi", additional_context=original)

    reader_block = next(
        b for b in assembled.context_blocks if b.source_name == "reader"
    )
    assert reader_block.content == "saw=handoff_value"
    # additional_context is copied into session_context...
    assert assembled.session_context["seed"] == 1
    assert assembled.session_context["handoff_key"] == "handoff_value"
    # ...and the caller's dict is not mutated.
    assert original == {"seed": 1}


# ---------------------------------------------------------------------------
# Cache breakpoints (AssembledPrompt.full_system_prompt)
# ---------------------------------------------------------------------------

def test_cache_breakpoints_stable_and_semistable_placement(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True)
    # Sanity-pin the tier constants the placement logic depends on.
    assert config.PROMPT_CACHE_STABLE_PRIORITY == 10
    assert config.PROMPT_CACHE_SEMISTABLE_PRIORITY == 28

    assembled = AssembledPrompt(
        system_prompt="SYS",
        user_message="hi",
        context_blocks=[
            block("b30", 30, "P30"),  # deliberately unsorted input
            block("b5", 5, "P5"),
            block("b28", 28, "P28"),
            block("b10", 10, "P10"),
            block("b25", 25, "P25"),
        ],
        session_context={},
    )

    parts = assembled.full_system_prompt.split("\n\n")
    # Stable BP after the last priority<=10 block; semi-stable BP after the
    # last priority<=28 block.
    assert parts == ["SYS", "P5", "P10", BP, "P25", "P28", BP, "P30"]


def test_cache_breakpoints_degenerate_all_high_priority(monkeypatch):
    # Degenerate set: every block is dynamic (> both tiers). Current
    # behavior: the stable BP lands before the FIRST block and the
    # semi-stable BP before the SECOND — the "stable" cached segment is
    # just the base system prompt, and the second segment is a single
    # dynamic block. Documented as intended (breakpoints are still legal,
    # just low-value).
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True)
    assembled = AssembledPrompt(
        system_prompt="SYS",
        user_message="hi",
        context_blocks=[
            block("a", 50, "A"), block("b", 50, "B"), block("c", 50, "C")
        ],
        session_context={},
    )
    parts = assembled.full_system_prompt.split("\n\n")
    assert parts == ["SYS", BP, "A", BP, "B", "C"]


def test_cache_breakpoints_all_stable_none_inserted(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True)
    assembled = AssembledPrompt(
        system_prompt="SYS",
        user_message="hi",
        context_blocks=[block("a", 5, "A"), block("b", 10, "B")],
        session_context={},
    )
    assert BP not in assembled.full_system_prompt


def test_cache_disabled_no_breakpoints(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", False)
    assembled = AssembledPrompt(
        system_prompt="SYS",
        user_message="hi",
        context_blocks=[block("a", 5, "A"), block("z", 90, "Z")],
        session_context={},
    )
    text = assembled.full_system_prompt
    assert BP not in text
    assert text == "SYS\n\nA\n\nZ"


# ---------------------------------------------------------------------------
# Per-source presence matrix (gated on/off)
# ---------------------------------------------------------------------------

def test_dev_mode_source_gated_on_config(monkeypatch):
    from prompt_builder.sources.dev_mode import DevModeSource

    source = DevModeSource()

    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)
    assert source.get_context("hi", {}) is None

    monkeypatch.setattr(config, "DEV_MODE_ENABLED", True)
    ctx = {}
    blk = source.get_context("hi", ctx)
    assert blk is not None and "dev_mode_notice" in blk.content
    assert ctx["dev_mode"] is True


def test_pattern_breaker_fires_on_interval_and_skips_pulses(monkeypatch):
    from prompt_builder.sources.pattern_breaker import PatternBreakerSource

    monkeypatch.setattr(config, "PATTERN_BREAKER_INTERVAL", 3)
    source = PatternBreakerSource()

    # Counter is stateful and in-memory: fires only when counter % N == 0.
    assert source.get_context("1", {}) is None
    assert source.get_context("2", {}) is None
    fired = source.get_context("3", {})
    assert fired is not None and "pattern_check" in fired.content
    assert fired.metadata["trigger_turn"] == 3

    # Pulse turns return None BEFORE the increment — they don't advance
    # the counter.
    assert source.get_context("pulse", {"is_pulse": True}) is None
    assert source.get_context("4", {}) is None
    assert source.get_context("5", {}) is None
    assert source.get_context("6", {}) is not None  # counter 6, not 7


def test_self_correction_present_except_on_pulse():
    from prompt_builder.sources.self_correction import SelfCorrectionSource

    source = SelfCorrectionSource()
    blk = source.get_context("hi", {})
    assert blk is not None and "self_correction" in blk.content
    assert source.get_context("hi", {"is_pulse": True}) is None


def test_response_scope_present_except_on_pulse():
    from prompt_builder.sources.response_scope import ResponseScopeSource

    source = ResponseScopeSource()
    blk = source.get_context("hi", {})
    assert blk is not None and "response_scope" in blk.content
    assert source.get_context("hi", {"is_pulse": True}) is None


def test_response_medium_voice_only():
    from prompt_builder.sources.response_medium import ResponseMediumSource

    source = ResponseMediumSource()
    voice = source.get_context("hi", {"input_medium": "voice"})
    assert voice is not None and "response_medium" in voice.content
    assert voice.metadata["medium"] == "voice"
    assert source.get_context("hi", {"input_medium": "text"}) is None
    assert source.get_context("hi", {}) is None


def test_semantic_memory_pulse_gate():
    from prompt_builder.sources.semantic_memory import SemanticMemorySource

    # Own instance — never the module singleton (it carries a warmth cache).
    source = SemanticMemorySource()
    # Pulse gate returns None before touching the vector store at all.
    assert source.get_context("hi", {"is_pulse": True}) is None


def _fake_search_result(mem_id, content, category, score=0.5):
    memory = SimpleNamespace(
        id=mem_id,
        content=content,
        memory_type="fact",
        memory_category=category,
        importance=0.6,
        batch_id=None,           # no batch → no scene clustering path
        derivation=None,
        source_timestamp=None,
        content_changed_at=datetime(2026, 9, 4),
        source_session_id=None,  # → expand_topic_warmth returns 0 early
        embedding=None,
        image_id=None,
    )
    return SimpleNamespace(
        memory=memory,
        combined_score=score,
        semantic_score=score,
        importance_score=0.0,
        freshness_score=0.0,
    )


def test_semantic_memory_returns_none_and_writes_session_context(monkeypatch):
    """Contract: SemanticMemorySource ALWAYS returns None. Retrieved
    memories travel via session_context['relevant_memories'] (injected
    into the user message downstream), never as a ContextBlock."""
    import prompt_builder.sources.semantic_memory as sm

    fact = _fake_search_result(1, "Alex likes strong coffee", "factual")

    class FakeVectorStore:
        def search(self, query, limit=10, memory_category=None,
                   min_score=0.0, **kwargs):
            if memory_category == "factual":
                return [fact]
            return []

    monkeypatch.setattr(sm, "get_vector_store", lambda: FakeVectorStore())
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)

    source = sm.SemanticMemorySource(min_score=0.0, dedup_enabled=False)
    ctx = {}
    result = source.get_context("what does alex drink?", ctx)

    assert result is None  # always None, even with results
    assert "relevant_memories" in ctx
    assert "Alex likes strong coffee" in ctx["relevant_memories"]
    meta = ctx["relevant_memories_metadata"]
    assert meta["memory_count"] == 1
    assert meta["factual_count"] == 1
    assert meta["episodic_count"] == 0


def test_semantic_memory_no_results_writes_nothing(monkeypatch):
    import prompt_builder.sources.semantic_memory as sm

    class EmptyStore:
        def search(self, *a, **k):
            return []

    monkeypatch.setattr(sm, "get_vector_store", lambda: EmptyStore())
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)

    source = sm.SemanticMemorySource(min_score=0.0, dedup_enabled=False)
    ctx = {}
    assert source.get_context("hi", ctx) is None
    assert "relevant_memories" not in ctx


# ---------------------------------------------------------------------------
# Default builder (real registration; no build() — that would pull DB/LLM)
# ---------------------------------------------------------------------------

def test_create_default_builder_ordering_and_singleton():
    from prompt_builder.sources.semantic_memory import get_semantic_memory_source

    builder = create_default_builder()
    try:
        names = builder.list_sources()

        # Registration never fails silently in the default set.
        priorities = [builder.get_source(n).priority for n in names]
        assert priorities == sorted(priorities), "sources not priority-sorted"

        # Fixed-priority anchors of the default set.
        assert names[0] == "dev_mode"                       # priority 5
        for a, b in [("core_memory", "intentions"),
                     ("intentions", "roster"),
                     ("roster", "system_pulse"),
                     ("system_pulse", "temporal")]:
            assert names.index(a) < names.index(b)

        # The real priority tie (CoreMemory=10 vs MemorySelfModel=10) is
        # resolved by registration order: core_memory registered first.
        if "memory_self_model" in names:
            assert names.index("core_memory") < names.index("memory_self_model")

        # The registered semantic source must be the module singleton —
        # otherwise two warmth caches diverge (documented invariant in
        # create_default_builder).
        assert builder.get_source("semantic_memory") is get_semantic_memory_source()
    finally:
        builder.shutdown()


# ---------------------------------------------------------------------------
# IntentionSource: next_session delivery + BUG-13
# ---------------------------------------------------------------------------

@pytest.fixture
def intention_env(fresh_db):
    """Fresh intention manager/engine singletons bound to the temp DB."""
    from agency.intentions import init_intention_manager, init_trigger_engine

    manager = init_intention_manager()
    engine = init_trigger_engine()
    return manager, engine


def test_next_session_reminder_delivered_at_session_start(intention_env):
    from prompt_builder.sources.intention_source import IntentionSource

    manager, _engine = intention_env
    iid = manager.create_intention(
        content="tell Alex about the seam retrieval result",
        trigger_type="next_session",
    )
    assert iid is not None

    source = IntentionSource()
    blk = source.get_context("hello", {"is_session_start": True})

    assert blk is not None
    assert "LEFT FOR THIS SESSION" in blk.content
    assert "tell Alex about the seam retrieval result" in blk.content
    assert blk.metadata["delivered_count"] == 1
    # Delivery is completion.
    assert manager.get_intention(iid).status == "completed"


def test_next_session_reminder_untouched_mid_session(intention_env):
    from prompt_builder.sources.intention_source import IntentionSource

    manager, _engine = intention_env
    iid = manager.create_intention(
        content="a mid-session no-touch reminder",
        trigger_type="next_session",
    )

    source = IntentionSource()
    blk = source.get_context("hello", {})  # not session start

    assert blk is not None
    assert manager.get_intention(iid).status == "pending"
    assert blk.metadata["delivered_count"] == 0
    assert blk.metadata["pending_count"] == 1


def test_bug13_exception_after_delivery_must_not_lose_reminder(
    intention_env, monkeypatch
):
    from agency.intentions.trigger_engine import TriggerEngine
    from prompt_builder.sources.intention_source import IntentionSource

    manager, _engine = intention_env
    iid = manager.create_intention(
        content="remember to water the plants",
        trigger_type="next_session",
    )
    assert iid is not None

    # Force a failure AFTER delivery/completion: get_context_summary runs
    # right after _deliver_next_session inside get_context.
    def boom(self, now=None):
        raise RuntimeError("simulated failure after delivery")

    monkeypatch.setattr(TriggerEngine, "get_context_summary", boom)

    source = IntentionSource()
    blk = source.get_context("hello", {"is_session_start": True})

    delivered_in_prompt = (
        blk is not None and "remember to water the plants" in blk.content
    )
    status = manager.get_intention(iid).status
    # Intended invariant: delivered-in-prompt OR still recoverable.
    assert delivered_in_prompt or status in ("pending", "triggered"), (
        f"reminder lost: not in prompt and status={status!r}"
    )
