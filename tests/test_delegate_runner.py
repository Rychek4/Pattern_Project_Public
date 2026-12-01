"""
Structured delegate runner tests (agency/delegate_runner.py) and the watch
detector's refactor onto it.

Headless: the Anthropic client and the web-search limiter are faked at the
runner's module bindings; responses are real llm.types.AnthropicResponse
objects so the field contract stays honest. The detector tests assert the
pre-refactor behavior is preserved — same error strings, same tool-first /
sentinel-fallback parsing — with the watch tests elsewhere as the wider net.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config
from llm.types import AnthropicResponse, ToolCall
from agency import delegate_runner
from agency.delegate_runner import run_structured_task

RESULT_TOOL = {
    "name": "record_finding",
    "description": "Report the finding.",
    "input_schema": {
        "type": "object",
        "properties": {"summary": {"type": "string"}},
        "required": ["summary"],
    },
}


class FakeLimiter:
    def __init__(self, available=True, max_uses=3):
        self.available = available
        self.max_uses = max_uses
        self.recorded = []

    def is_available(self):
        return self.available

    def get_max_for_request(self):
        return self.max_uses

    def record_usage(self, n):
        self.recorded.append(n)


class FakeClient:
    """Yields queued responses; records the messages of each call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


def _resp(text="", tool_input=None, success=True, error=None,
          tool_name="record_finding", searches=0):
    tool_calls = []
    if tool_input is not None:
        tool_calls = [ToolCall(id="t1", name=tool_name, input=tool_input)]
    return AnthropicResponse(
        text=text, input_tokens=100, output_tokens=20, success=success,
        error=error, tool_calls=tool_calls, web_searches_used=searches,
    )


@pytest.fixture
def no_web(monkeypatch):
    limiter = FakeLimiter()
    monkeypatch.setattr(delegate_runner, "get_web_search_limiter", lambda: limiter)
    return limiter


def _use_client(monkeypatch, client):
    monkeypatch.setattr(delegate_runner, "get_anthropic_client", lambda: client)
    return client


# ---------------------------------------------------------------------------
# Runner core
# ---------------------------------------------------------------------------

def test_tool_call_first_round(fresh_db, monkeypatch):
    client = _use_client(monkeypatch, FakeClient([
        _resp(text="checking", tool_input={"summary": "all quiet"}),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system")
    assert r.ok and r.data == {"summary": "all quiet"}
    assert r.rounds == 1
    # The delegate got exactly the task and the one result tool.
    assert client.calls[0]["messages"] == [{"role": "user", "content": "task"}]
    assert client.calls[0]["tools"] == [RESULT_TOOL]
    assert client.calls[0]["model"] == config.DELEGATION_MODEL


def test_nudge_round_when_model_answers_in_text(fresh_db, monkeypatch):
    client = _use_client(monkeypatch, FakeClient([
        _resp(text="The finding is that all is quiet."),
        _resp(tool_input={"summary": "all quiet"}),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system", max_rounds=3)
    assert r.ok and r.rounds == 2
    assert "all is quiet" in r.text
    # Round 2 carried the model's turn plus a nudge naming the tool.
    msgs = client.calls[1]["messages"]
    assert msgs[1]["role"] == "assistant"
    assert "record_finding" in msgs[2]["content"]


def test_tool_never_called_returns_text_for_fallback(fresh_db, monkeypatch):
    _use_client(monkeypatch, FakeClient([
        _resp(text="ANSWER: 42"), _resp(text="still just text"),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system", max_rounds=2)
    assert not r.ok
    assert "not called" in r.error
    assert "ANSWER: 42" in r.text and "still just text" in r.text
    assert r.rounds == 2


def test_tool_never_called_names_the_last_stop_reason(fresh_db, monkeypatch):
    # On a model that thinks by default, "ran out of max_tokens while
    # thinking" and "declined" both end with no tool call. The error has to
    # say which, or every such failure reads as an uncooperative model.
    resp = _resp(text="")
    resp.stop_reason = "max_tokens"
    _use_client(monkeypatch, FakeClient([resp]))
    r = run_structured_task("task", RESULT_TOOL, "system", max_rounds=1)
    assert not r.ok
    assert "not called" in r.error and "max_tokens" in r.error


def test_default_cap_leaves_room_for_thinking(fresh_db, monkeypatch):
    # Thinking shares max_tokens with the answer on the delegation model, so
    # the runner's default must stay well above an answer-sized cap.
    client = _use_client(monkeypatch, FakeClient([
        _resp(tool_input={"summary": "x"}),
    ]))
    run_structured_task("task", RESULT_TOOL, "system")
    assert client.calls[0]["max_tokens"] >= 4096


def test_api_failure_surfaces_error(fresh_db, monkeypatch):
    _use_client(monkeypatch, FakeClient([
        _resp(success=False, error="overloaded"),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system")
    assert not r.ok and r.error == "overloaded"


def test_required_web_search_gates_up_front(fresh_db, monkeypatch):
    monkeypatch.setattr(delegate_runner, "get_web_search_limiter",
                        lambda: FakeLimiter(available=False))
    r = run_structured_task("task", RESULT_TOOL, "system", enable_web_search=True)
    assert not r.ok and r.error == "web search unavailable"

    monkeypatch.setattr(delegate_runner, "get_web_search_limiter",
                        lambda: FakeLimiter(max_uses=0))
    r = run_structured_task("task", RESULT_TOOL, "system", enable_web_search=True)
    assert not r.ok and r.error == "web search daily budget exhausted"


def test_web_search_usage_recorded_against_budget(fresh_db, monkeypatch):
    limiter = FakeLimiter(max_uses=3)
    monkeypatch.setattr(delegate_runner, "get_web_search_limiter", lambda: limiter)
    _use_client(monkeypatch, FakeClient([
        _resp(tool_input={"summary": "x"}, searches=2),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system", enable_web_search=True)
    assert r.ok and r.web_searches_used == 2
    assert limiter.recorded == [2]


def test_every_round_is_cost_metered(fresh_db, monkeypatch):
    from core.cost_ledger import sum_job_costs
    _use_client(monkeypatch, FakeClient([
        _resp(text="thinking..."), _resp(tool_input={"summary": "x"}),
    ]))
    r = run_structured_task("task", RESULT_TOOL, "system", max_rounds=2,
                            job_type="newspaper:wire_room", job_ref="edition-1")
    assert r.ok
    s = sum_job_costs(job_type="newspaper:wire_room", job_ref="edition-1")
    assert s.calls == 2
    assert s.tokens_in == 200


# ---------------------------------------------------------------------------
# Watch detector on the runner — behavior preserved
# ---------------------------------------------------------------------------

class FakeWatch:
    id = 7
    question = "Is the bridge open?"
    answer_shape = "yes-no"


def test_check_watch_happy_path_via_typed_tool(fresh_db, monkeypatch, no_web):
    _use_client(monkeypatch, FakeClient([
        _resp(tool_input={"determined": True, "answer": True},
              tool_name="record_answer"),
    ]))
    from agency.watches.detector import check_watch
    res = check_watch(FakeWatch())
    assert res.ok and res.answer == "yes" and res.error is None


def test_check_watch_does_not_shrink_the_runner_cap(fresh_db, monkeypatch, no_web):
    # The watch searches, thinks, then reports in one round. An answer-sized
    # cap (it passed 1024 on Haiku 4.5) starves the report on Haiku 5.5.
    client = _use_client(monkeypatch, FakeClient([
        _resp(tool_input={"determined": True, "answer": True},
              tool_name="record_answer"),
    ]))
    from agency.watches.detector import check_watch
    check_watch(FakeWatch())
    assert client.calls[0]["max_tokens"] >= 4096


def test_check_watch_sentinel_fallback(fresh_db, monkeypatch, no_web):
    _use_client(monkeypatch, FakeClient([
        _resp(text="Some prose.\nANSWER: NO"),
    ]))
    from agency.watches.detector import check_watch
    res = check_watch(FakeWatch())
    assert res.ok and res.answer == "no"


def test_check_watch_undetermined_keeps_error_string(fresh_db, monkeypatch, no_web):
    _use_client(monkeypatch, FakeClient([
        _resp(text="Sources conflict.",
              tool_input={"determined": False, "answer": True},
              tool_name="record_answer"),
    ]))
    from agency.watches.detector import check_watch
    res = check_watch(FakeWatch())
    assert not res.ok
    assert res.error == "no definite typed answer (undetermined / unparseable)"


def test_check_watch_budget_exhausted_keeps_error_string(fresh_db, monkeypatch):
    monkeypatch.setattr(delegate_runner, "get_web_search_limiter",
                        lambda: FakeLimiter(max_uses=0))
    from agency.watches.detector import check_watch
    res = check_watch(FakeWatch())
    assert not res.ok and res.error == "web search daily budget exhausted"


def test_check_watch_spend_lands_in_ledger_keyed_by_watch(fresh_db, monkeypatch, no_web):
    from core.cost_ledger import sum_job_costs
    _use_client(monkeypatch, FakeClient([
        _resp(tool_input={"determined": True, "answer": False},
              tool_name="record_answer"),
    ]))
    from agency.watches.detector import check_watch
    assert check_watch(FakeWatch()).answer == "no"
    s = sum_job_costs(job_type="watch_check", job_ref="7")
    assert s.calls == 1


# ---------------------------------------------------------------------------
# Process-panel grouping
# ---------------------------------------------------------------------------

class _Bus:
    def __init__(self):
        self.events = []

    def emit_event(self, event_type, **kwargs):
        self.events.append((event_type, kwargs))


def test_background_task_names_its_own_panel_group(monkeypatch, no_web):
    """A caller outside any turn (the watch worker) labels its task; both
    of the task's panel events then carry one shared group id."""
    bus = _Bus()
    monkeypatch.setattr(delegate_runner, "get_process_event_bus", lambda: bus)
    _use_client(monkeypatch, FakeClient([_resp(tool_input={"summary": "x"})]))

    run_structured_task("q", RESULT_TOOL, "sys", max_rounds=1,
                        background_label="Watch W-14")

    (_, start), (_, done) = bus.events
    assert start["group_label"] == done["group_label"] == "Watch W-14"
    assert start["group_id"] == done["group_id"]
    assert start["group_id"].startswith("bg_")


def test_in_turn_task_joins_the_running_turn(monkeypatch, no_web):
    bus = _Bus()
    monkeypatch.setattr(delegate_runner, "get_process_event_bus", lambda: bus)
    _use_client(monkeypatch, FakeClient([_resp(tool_input={"summary": "x"})]))

    run_structured_task("q", RESULT_TOOL, "sys", max_rounds=1)

    assert all("group_id" not in kw for _, kw in bus.events)


def test_failed_task_says_so_on_the_panel(monkeypatch, no_web):
    bus = _Bus()
    monkeypatch.setattr(delegate_runner, "get_process_event_bus", lambda: bus)
    _use_client(monkeypatch, FakeClient([_resp(text="no tool")]))

    result = run_structured_task("q", RESULT_TOOL, "sys", max_rounds=1)

    assert not result.ok
    assert "failed: record_finding tool not called" in bus.events[-1][1]["detail"]
