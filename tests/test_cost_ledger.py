"""
Cost ledger tests (core/cost_ledger.py).

Covers: recording + aggregation against the real temp-SQLite schema,
longest-prefix price matching for dated model IDs, NULL usd for unpriced
models, the ambient job-context override, and the never-raises contract
(a DB failure must be swallowed and ledgered, not propagated).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config
from core import cost_ledger
from core.cost_ledger import (
    CostSummary,
    estimate_usd,
    job_context,
    record_job_cost,
    record_llm_response,
    sum_job_costs,
)


class FakeLLMResponse:
    """Duck-typed stand-in for llm.router.LLMResponse's cost fields."""

    def __init__(self, model="claude-haiku-4-5-20251001", tokens_in=100,
                 tokens_out=50, cache_read=0, cache_creation=0):
        self.model = model
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.cache_read = cache_read
        self.cache_creation = cache_creation


# ---------------------------------------------------------------------------
# Price estimation
# ---------------------------------------------------------------------------

def test_estimate_usd_prefix_matches_dated_id():
    # The dated Haiku ID must resolve to the claude-haiku-4-5 family entry.
    usd = estimate_usd("claude-haiku-4-5-20251001", 1_000_000, 0, 0, 0)
    assert usd == pytest.approx(config.MODEL_PRICES["claude-haiku-4-5"]["in"])


def test_estimate_usd_longest_prefix_wins():
    # claude-opus-5 must match its own entry, not the shorter claude-opus-4
    # family prefix (which doesn't prefix-match it anyway) — and a 4.x ID must
    # land on the family entry rather than a 5-series one.
    assert estimate_usd("claude-opus-4-8", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["claude-opus-4"]["in"]
    )
    assert estimate_usd("claude-opus-5", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["claude-opus-5"]["in"]
    )
    # claude-opus-5-5 is priced below Opus 5 and must not be billed at the
    # shorter "claude-opus-5" row.
    assert estimate_usd("claude-opus-5-5", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["claude-opus-5-5"]["in"]
    )
    assert config.MODEL_PRICES["claude-opus-5-5"]["in"] < config.MODEL_PRICES["claude-opus-5"]["in"]
    # claude-sonnet-5-5 has its own row (same list price as Sonnet 5 at launch).
    assert estimate_usd("claude-sonnet-5-5", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["claude-sonnet-5-5"]["in"]
    )
    # claude-haiku-5-5 has its own row (it prefix-matches nothing else) and is
    # priced an order of magnitude below Haiku 4.5.
    assert estimate_usd("claude-haiku-5-5", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["claude-haiku-5-5"]["in"]
    )
    assert config.MODEL_PRICES["claude-haiku-5-5"]["in"] < config.MODEL_PRICES["claude-haiku-4-5"]["in"]
    # gemini-4-argon has its own row (intro rate) and must not fall through to
    # NULL like 3.1 Pro Preview does.
    assert estimate_usd("gemini-4-argon", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["gemini-4-argon"]["in"]
    )
    assert config.MODEL_PRICES["gemini-4-argon"]["in"] > config.MODEL_PRICES["gemini-3.8-flash"]["in"]
    # gemini-4-hydrogen has its own row too; it prefix-matches neither Argon's
    # row nor any Flash row, so without one it would record a NULL estimate.
    assert estimate_usd("gemini-4-hydrogen", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["gemini-4-hydrogen"]["in"]
    )
    assert config.MODEL_PRICES["gemini-4-hydrogen"]["in"] < config.MODEL_PRICES["gemini-4-argon"]["in"]
    # gemini-4-neon likewise: its own row, priced above Hydrogen, with cached
    # input at the Gemini 4 rows' 95% discount.
    assert estimate_usd("gemini-4-neon", 1_000_000, 0, 0, 0) == pytest.approx(
        config.MODEL_PRICES["gemini-4-neon"]["in"]
    )
    assert config.MODEL_PRICES["gemini-4-neon"]["in"] > config.MODEL_PRICES["gemini-4-hydrogen"]["in"]
    assert config.MODEL_PRICES["gemini-4-neon"]["cache_read"] == pytest.approx(
        0.05 * config.MODEL_PRICES["gemini-4-neon"]["in"]
    )


def test_estimate_usd_unknown_model_is_none():
    assert estimate_usd("gemini-3-flash", 1000, 1000, 0, 0) is None


def test_estimate_usd_sums_all_four_buckets():
    p = config.MODEL_PRICES["claude-haiku-4-5"]
    usd = estimate_usd("claude-haiku-4-5", 1_000_000, 1_000_000,
                       1_000_000, 1_000_000)
    assert usd == pytest.approx(
        p["in"] + p["out"] + p["cache_read"] + p["cache_write"]
    )


# ---------------------------------------------------------------------------
# Recording + aggregation (real temp DB)
# ---------------------------------------------------------------------------

def test_record_and_sum_roundtrip(fresh_db):
    record_job_cost("watch_check", "claude-haiku-4-5-20251001",
                    tokens_in=200, tokens_out=80, job_ref="7")
    record_job_cost("watch_check", "claude-haiku-4-5-20251001",
                    tokens_in=100, tokens_out=40, job_ref="8")
    record_job_cost("task:pulse_action", "claude-sonnet-4-6",
                    tokens_in=5000, tokens_out=900)

    all_costs = sum_job_costs()
    assert all_costs.calls == 3
    assert all_costs.tokens_in == 5300
    assert all_costs.tokens_out == 1020
    assert all_costs.unpriced_calls == 0
    assert all_costs.usd_estimate > 0

    watches = sum_job_costs(job_type="watch_check")
    assert watches.calls == 2
    assert watches.tokens_in == 300

    one_watch = sum_job_costs(job_type="watch_check", job_ref="7")
    assert one_watch.calls == 1
    assert one_watch.tokens_out == 80


def test_unknown_model_records_tokens_with_null_usd(fresh_db):
    record_job_cost("task:conversation", "gemini-3-flash",
                    tokens_in=1000, tokens_out=500)
    s = sum_job_costs(job_type="task:conversation")
    assert s.calls == 1
    assert s.tokens_in == 1000
    assert s.unpriced_calls == 1
    assert s.usd_estimate == 0.0


def test_zero_token_calls_are_not_recorded(fresh_db):
    record_job_cost("task:conversation", "claude-haiku-4-5")
    assert sum_job_costs().calls == 0


# ---------------------------------------------------------------------------
# Job context
# ---------------------------------------------------------------------------

def test_record_llm_response_uses_fallback_label(fresh_db):
    record_llm_response(FakeLLMResponse(), "task:delegation")
    s = sum_job_costs(job_type="task:delegation")
    assert s.calls == 1


def test_job_context_overrides_fallback_and_resets(fresh_db):
    with job_context("newspaper:wire_room", job_ref="edition-1"):
        record_llm_response(FakeLLMResponse(), "task:delegation")
    record_llm_response(FakeLLMResponse(), "task:delegation")

    edition = sum_job_costs(job_ref="edition-1")
    assert edition.calls == 1
    assert sum_job_costs(job_type="newspaper:wire_room").calls == 1
    # After the block exits, the fallback label applies again.
    assert sum_job_costs(job_type="task:delegation").calls == 1


# ---------------------------------------------------------------------------
# Streaming wrapper (router.chat_stream metering)
# ---------------------------------------------------------------------------

class FakeStreamingState:
    """Duck-typed stand-in for llm.types.StreamingState's cost fields."""

    def __init__(self, model="claude-sonnet-4-6", input_tokens=0, output_tokens=0):
        self.model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0


def _bare_router():
    """LLMRouter without __init__ (no API clients) — the chat_stream wrapper
    only touches _chat_stream_impl, which each test monkeypatches."""
    from llm.router import LLMRouter
    return LLMRouter.__new__(LLMRouter)


def test_chat_stream_records_each_attempt_once(fresh_db, monkeypatch):
    # Two distinct states = a failed primary attempt plus a failover retry;
    # each must produce exactly one row with its final token counts.
    primary = FakeStreamingState(input_tokens=40, output_tokens=5)
    failover = FakeStreamingState(model="claude-opus-4-8",
                                  input_tokens=40, output_tokens=200)

    def fake_impl(self, **kwargs):
        yield "a", primary
        primary.output_tokens = 10   # counts accrue while streaming
        yield "b", primary
        yield "c", failover

    from llm import router as router_mod
    monkeypatch.setattr(router_mod.LLMRouter, "_chat_stream_impl", fake_impl)

    r = _bare_router()
    chunks = [c for c, _ in r.chat_stream(messages=[], system_prompt="x")]
    assert chunks == ["a", "b", "c"]

    s = sum_job_costs(job_type="task:conversation")
    assert s.calls == 2
    assert s.tokens_out == 210  # primary's FINAL count (10), not the mid-stream 5


def test_chat_stream_records_on_early_generator_close(fresh_db, monkeypatch):
    # A client disconnect closes the generator mid-stream; the tokens that
    # had accrued by then must still be recorded (GeneratorExit → finally).
    state = FakeStreamingState(input_tokens=30, output_tokens=7)

    def fake_impl(self, **kwargs):
        yield "a", state
        yield "b", state

    from llm import router as router_mod
    monkeypatch.setattr(router_mod.LLMRouter, "_chat_stream_impl", fake_impl)

    gen = _bare_router().chat_stream(messages=[], system_prompt="x")
    next(gen)
    gen.close()

    s = sum_job_costs(job_type="task:conversation")
    assert s.calls == 1
    assert s.tokens_out == 7


# ---------------------------------------------------------------------------
# Never-raises contract (failure visibility)
# ---------------------------------------------------------------------------

def test_record_never_raises_and_ledgers_on_db_failure(monkeypatch):
    events = []
    monkeypatch.setattr(cost_ledger, "record_health_event",
                        lambda system, sev, msg: events.append((system, sev, msg)))

    import core.database as dbmod

    def boom():
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(dbmod, "get_database", boom)

    # Must not raise into the caller.
    record_job_cost("watch_check", "claude-haiku-4-5", tokens_in=10)

    assert any(e[0] == "cost_ledger" for e in events)


def test_sum_returns_empty_summary_on_db_failure(monkeypatch):
    monkeypatch.setattr(cost_ledger, "record_health_event",
                        lambda *a: None)
    import core.database as dbmod
    monkeypatch.setattr(dbmod, "get_database",
                        lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert sum_job_costs() == CostSummary()

