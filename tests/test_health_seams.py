"""The four health seams: round, tool, process (start + retry).

Provider seams are exercised by their own client tests. These pin the
three added in Sep 2026, each at its single chokepoint, and the contract
that reporting never raises into the caller.
"""

from types import SimpleNamespace

import pytest

import core.health_ledger as hl
from core.round_recorder import RoundRecorder


@pytest.fixture
def events(monkeypatch):
    captured = []
    monkeypatch.setattr(
        hl, "record_health_event",
        lambda system, sev, msg, _c=captured: _c.append((system, sev, msg)),
    )
    return captured


# ── Round boundary ───────────────────────────────────────────────────────

def _engine_stub(recorder=None):
    """ChatEngine is heavy; _record_round_failure only touches the recorder."""
    from engine.chat_engine import ChatEngine
    stub = SimpleNamespace(_round_recorder=recorder or RoundRecorder())
    return lambda *a, **kw: ChatEngine._record_round_failure(stub, *a, **kw), stub


def _round_with_passes(tools):
    rec = RoundRecorder()
    rec.start_round()
    for names in tools:
        rec.record_request(system_prompt="s", messages=[], tools=[], model="m",
                           temperature=0.7, thinking_enabled=False)
        rec.record_response(
            response_text="", thinking_text="",
            tool_calls=[{"id": n, "name": n, "input": {}} for n in names],
            raw_content=[], stop_reason="tool_use", tokens_in=0, tokens_out=0,
        )
    return rec


def test_round_failure_records_engine_error_with_round_summary(events):
    rec = _round_with_passes([["search_memories"], ["write_file"]])
    report, _ = _engine_stub(rec)
    report("reminder", TypeError("got an unexpected keyword argument 'model'"))
    assert events == [(
        "engine", "error",
        "reminder round failed: got an unexpected keyword argument 'model' "
        "(after 2 passes; tools: search_memories, write_file)",
    )]


def test_round_failure_without_recorder_round_omits_summary(events):
    # Telegram / deferred retry never start a recorder round; the recorder
    # may still hold the previous round, which must not be reported as theirs.
    rec = _round_with_passes([["write_file"]])
    report, _ = _engine_stub(rec)
    report("telegram", RuntimeError("boom"), include_round=False)
    assert events == [("engine", "error", "telegram round failed: boom")]


def test_round_failure_never_raises(monkeypatch):
    def explode(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(hl, "record_health_event", explode)
    report, _ = _engine_stub()
    report("message", ValueError("x"))  # must not propagate


# ── Tool boundary ────────────────────────────────────────────────────────

def test_tool_handler_exception_records_tools_error(monkeypatch):
    import agency.tools.executor as ex
    captured = []
    monkeypatch.setattr(ex, "record_health_event",
                        lambda s, sev, m: captured.append((s, sev, m)))
    executor = ex.ToolExecutor()

    def bad_handler(inp, tool_use_id, ctx):
        raise KeyError("missing")
    executor._handlers["explode"] = bad_handler

    result = executor.execute("explode", {}, "toolu_1", {})
    assert result.is_error
    assert captured == [("tools", "error", "explode raised KeyError: 'missing'")]


def test_tool_error_result_is_not_a_health_event(monkeypatch):
    import agency.tools.executor as ex
    captured = []
    monkeypatch.setattr(ex, "record_health_event",
                        lambda s, sev, m: captured.append((s, sev, m)))
    executor = ex.ToolExecutor()
    executor._handlers["soft"] = lambda inp, i, ctx: ex.ToolResult(
        tool_use_id=i, tool_name="soft", content="no such file", is_error=True)

    result = executor.execute("soft", {}, "toolu_2", {})
    assert result.is_error
    assert captured == []


# ── Process boundary: start ──────────────────────────────────────────────

def test_process_start_is_a_warning_on_process(events):
    hl.record_process_start()
    assert events == [("process", "warning", "Process started")]
