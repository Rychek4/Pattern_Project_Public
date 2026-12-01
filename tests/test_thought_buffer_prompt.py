"""
Thought buffer prompt surfaces — the rendered block, the tool_stance line,
and the end-of-set nudge in the tool loop.

The nudge tests drive ToolResponseHelper.process_response with a scripted
router: each scripted response is what the "model" says on the next call.
The tool the model calls is executed for real against a temp database, so a
recorded note is asserted in the store rather than on a mock.
"""

from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from llm.router import LLMProvider, LLMResponse, TaskType  # noqa: E402
from llm.types import ToolCall  # noqa: E402
from memory.thought_buffer import ThoughtBufferEntry, get_thought_buffer  # noqa: E402
from prompt_builder.sources.thought_buffer import (  # noqa: E402
    LARGE_RENDER_CHARS,
    ThoughtBufferSource,
    render_day_scale,
)
from prompt_builder.sources.tool_stance import (  # noqa: E402
    THOUGHT_BUFFER_STANCE_LINE,
    ToolStanceSource,
)
from agency.tools.definitions import get_tool_definitions  # noqa: E402
from agency.tools.response_helper import (  # noqa: E402
    EMPTY_FINAL_PULSE_NOTICE,
    THOUGHT_BUFFER_NUDGE,
    ToolResponseHelper,
    _thought_nudge_qualifies,
)


# ---------------------------------------------------------------------------
# Day-scale rendering
# ---------------------------------------------------------------------------

NOON = datetime(2026, 9, 9, 12, 0)


@pytest.mark.parametrize("then, expected", [
    (datetime(2026, 9, 9, 9, 30), "this morning"),
    (datetime(2026, 9, 9, 11, 59), "this morning"),
    (datetime(2026, 9, 8, 20, 15), "yesterday evening"),
    (datetime(2026, 9, 8, 14, 0), "yesterday afternoon"),
    (datetime(2026, 9, 7, 8, 0), "2 days ago"),
    (datetime(2026, 9, 6, 23, 59), "3 days ago"),
])
def test_render_day_scale_never_says_minutes_or_hours(then, expected):
    assert render_day_scale(NOON, then) == expected


def test_render_day_scale_uses_calendar_days_not_elapsed_hours():
    """23:50 last night is 'yesterday', even though it's only 10 minutes ago."""
    now = datetime(2026, 9, 9, 0, 0)
    assert render_day_scale(now, datetime(2026, 9, 8, 23, 50)) == "yesterday evening"


# ---------------------------------------------------------------------------
# The rendered block
# ---------------------------------------------------------------------------

@pytest.fixture
def store(fresh_db):
    config.THOUGHT_BUFFER_ENABLED = True
    config.THOUGHT_BUFFER_WINDOW_DAYS = 3
    config.THOUGHT_BUFFER_MAX_ENTRIES = None
    import memory.thought_buffer as tb
    tb._buffer = None
    return get_thought_buffer()


def test_empty_buffer_renders_no_block(store):
    assert ThoughtBufferSource().get_context("hi", {}) is None


def test_block_shape_and_placement(store):
    store.record(
        "Alex raised Jordan's recital. Looked for the follow-up date — memories "
        "under three phrasings, then the calendar. All empty.",
        "chat",
    )
    block = ThoughtBufferSource().get_context("hi", {})

    assert block is not None
    assert block.placement == "live_message"
    assert block.content.startswith("<already_tried>")
    assert block.content.rstrip().endswith("</already_tried>")
    assert "[this " in block.content and "· chat]" in block.content
    assert "Continue from here. Don't restate what these already cover." in block.content
    assert block.metadata["entry_count"] == 1
    assert block.metadata["char_count"] == len(block.content)


def test_block_renders_in_pulses_too(store):
    """Cross-caller pickup is the payoff; a pulse-type partition would sever it."""
    store.record("Considered sending the score, didn't.", "chat")
    assert ThoughtBufferSource().get_context("pulse", {"is_pulse": True}) is not None


def test_entries_render_oldest_first_with_day_scale_stamps(store, fresh_db):
    older = ThoughtBufferEntry("older thing", "chat", datetime.now() - timedelta(days=2))
    newer = ThoughtBufferEntry("newer thing", "action pulse", datetime.now())
    fresh_db.set_state("thought_buffer", [newer.to_state(), older.to_state()])

    content = ThoughtBufferSource().get_context("hi", {}).content
    assert content.index("older thing") < content.index("newer thing")
    assert "[2 days ago · chat]" in content
    assert "· action pulse]" in content


def test_store_failure_omits_block_rather_than_raising(store, monkeypatch):
    monkeypatch.setattr(store, "get_window", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert ThoughtBufferSource().get_context("hi", {}) is None


def test_large_render_is_flagged(store, monkeypatch):
    warnings = []
    monkeypatch.setattr(
        "prompt_builder.sources.thought_buffer.log_warning",
        lambda msg, **kw: warnings.append(msg),
    )
    ThoughtBufferSource._monitor(entry_count=30, char_count=LARGE_RENDER_CHARS + 1)
    assert warnings and "large" in warnings[0].lower()


# ---------------------------------------------------------------------------
# tool_stance line
# ---------------------------------------------------------------------------

def test_stance_line_sits_inside_the_trigger_list():
    content = ToolStanceSource().get_context("hi", {"current_user": "alex"}).content
    assert THOUGHT_BUFFER_STANCE_LINE.strip() in content
    # Inside the list, before the paragraph that closes it.
    assert content.index("record it as already tried") < content.index("The default is to REACH")


def test_stance_anchor_is_the_last_trigger_item():
    """The buffer line is spliced in by str.replace on the anchor, and a
    missing anchor is a silent no-op. Pin the anchor to the list's last item
    so the next edit to the trigger list can't quietly drop the line."""
    from prompt_builder.sources.tool_stance import (
        TOOL_STANCE_TEMPLATE, THOUGHT_BUFFER_STANCE_ANCHOR)
    assert THOUGHT_BUFFER_STANCE_ANCHOR in TOOL_STANCE_TEMPLATE
    after = TOOL_STANCE_TEMPLATE.split(THOUGHT_BUFFER_STANCE_ANCHOR, 1)[1]
    assert not after.lstrip("\n").startswith("- ")


def test_stance_names_no_retired_tools():
    """Webcam capture left with the headless VPS; idle pulse timers gave way
    to wall-clock schedules. Neither may be offered as a reflex."""
    content = ToolStanceSource().get_context("hi", {"current_user": "alex"}).content
    assert "webcam" not in content.lower()
    assert "pulse timer" not in content.lower()


def test_stance_line_disappears_with_the_kill_switch():
    config.THOUGHT_BUFFER_ENABLED = False
    try:
        content = ToolStanceSource().get_context("hi", {"current_user": "alex"}).content
        assert "already tried" not in content
    finally:
        config.THOUGHT_BUFFER_ENABLED = True


# ---------------------------------------------------------------------------
# Nudge qualification
# ---------------------------------------------------------------------------

def test_pulses_always_qualify_even_at_one_pass():
    config.THOUGHT_BUFFER_MIN_PASSES = 3
    assert _thought_nudge_qualifies(TaskType.PULSE_ACTION, 1)
    assert _thought_nudge_qualifies(TaskType.PULSE_REFLECTIVE, 1)


def test_chat_qualifies_only_past_the_threshold():
    config.THOUGHT_BUFFER_MIN_PASSES = 3
    assert not _thought_nudge_qualifies(TaskType.CONVERSATION, 2)
    assert _thought_nudge_qualifies(TaskType.CONVERSATION, 3)


def test_kill_switch_disqualifies_everything():
    config.THOUGHT_BUFFER_ENABLED = False
    try:
        assert not _thought_nudge_qualifies(TaskType.PULSE_ACTION, 9)
    finally:
        config.THOUGHT_BUFFER_ENABLED = True


# ---------------------------------------------------------------------------
# The nudge in the loop
# ---------------------------------------------------------------------------

def _reply(text, tool_calls=None, stop_reason=None):
    calls = tool_calls or []
    return LLMResponse(
        text=text,
        success=True,
        provider=LLMProvider.ANTHROPIC,
        model="test-model",
        stop_reason=stop_reason or ("tool_use" if calls else "end_turn"),
        tool_calls=calls,
        raw_content=[{"type": "text", "text": text}] if text else [],
    )


def _record_call(note, call_id="toolu_rec"):
    return ToolCall(id=call_id, name="record_already_tried", input={"note": note})


class ScriptedRouter:
    """Each call to chat() pops the next scripted response and logs the
    messages it was sent, so a test can inspect exactly what the model saw."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, **kwargs):
        # Snapshot the list: the loop keeps appending to the same history.
        self.calls.append({**kwargs, "messages": list(kwargs.get("messages") or [])})
        if not self.replies:
            raise AssertionError("router called more times than scripted")
        return self.replies.pop(0)

    def resolve_model(self, task_type):
        return "test-model"


@pytest.fixture
def loop(store):
    config.THOUGHT_BUFFER_MIN_PASSES = 3

    def run(first_reply, scripted, task_type=TaskType.CONVERSATION, tools=None):
        router = ScriptedRouter(scripted)
        helper = ToolResponseHelper(
            llm_router=router,
            system_prompt="sys",
            tools=tools if tools is not None else get_tool_definitions(),
            task_type=task_type,
        )
        result = helper.process_response(first_reply, history=[{"role": "user", "content": "hi"}])
        return result, router

    return run


def test_pulse_nudge_fires_and_records_the_note(loop, store):
    note = "Considered sending the 4-0 score, didn't — he was mid-conversation about Jordan."
    result, router = loop(
        _reply("(pulse thinking, no action)"),
        scripted=[_reply("", tool_calls=[_record_call(note)])],
        task_type=TaskType.PULSE_ACTION,
    )

    assert len(router.calls) == 1
    sent = router.calls[0]["messages"]
    assert sent[-1] == {"role": "user", "content": THOUGHT_BUFFER_NUDGE}
    # The set's own final message precedes the nudge so the model knows what it said.
    assert sent[-2]["role"] == "assistant"

    window = store.get_window()
    assert [e.note for e in window] == [note]
    assert window[0].caller == "action pulse"
    assert result.final_text == "(pulse thinking, no action)"
    assert result.passes_executed == 2


def test_nudge_pass_text_never_reaches_the_user(loop):
    result, _ = loop(
        _reply("Real reply to Alex."),
        scripted=[_reply("Nothing closed this time, moving on.")],
        task_type=TaskType.PULSE_ACTION,
    )
    assert result.final_text == "Real reply to Alex."


def test_nudge_pass_is_terminal_even_when_the_tool_is_called(loop):
    """One extra call, not two: the tool result is never sent back."""
    _, router = loop(
        _reply("done"),
        scripted=[_reply("", tool_calls=[_record_call("Checked the calendar — nothing.")])],
        task_type=TaskType.PULSE_ACTION,
    )
    assert len(router.calls) == 1


def test_short_chat_set_is_not_nudged(loop):
    result, router = loop(_reply("Quick answer."), scripted=[])
    assert router.calls == []
    assert result.final_text == "Quick answer."


def test_long_chat_set_is_nudged(loop, store):
    """Three passes: two tool rounds (search_memories, which errors harmlessly
    without a real index) then a final reply — then the nudge."""
    search = ToolCall(id="toolu_s1", name="search_memories", input={"query": "x"})
    first = _reply("", tool_calls=[search])
    scripted = [
        _reply("", tool_calls=[ToolCall(id="toolu_s2", name="search_memories", input={"query": "y"})]),
        _reply("Here's what I found."),
        _reply("", tool_calls=[_record_call("Searched memories two ways for X — nothing.")]),
    ]
    result, router = loop(first, scripted)

    assert result.final_text == "Here's what I found."
    assert router.calls[-1]["messages"][-1]["content"] == THOUGHT_BUFFER_NUDGE
    assert [e.note for e in store.get_window()] == ["Searched memories two ways for X — nothing."]


def test_every_follow_up_call_is_a_panel_round(loop, store):
    """The engine announces only a set's first model call. Each call the
    loop makes after it (two continuations and the nudge here) reports a
    start and a completion with its counts, so the process panel can draw
    it as a round (docs/reference/PROCESS_PANEL.md, "Rounds")."""
    from interface.process_panel import ProcessEventType, get_process_event_bus

    bus = get_process_event_bus()
    seen = []
    bus.add_callback(seen.append)
    try:
        search = ToolCall(id="toolu_s1", name="search_memories", input={"query": "x"})
        second = _reply("", tool_calls=[ToolCall(id="toolu_s2", name="search_memories", input={"query": "y"})])
        second.tokens_in, second.tokens_out, second.cache_read = 1200, 94, 7005
        loop(_reply("", tool_calls=[search]), [
            second,
            _reply("Here's what I found."),
            _reply("", tool_calls=[_record_call("Searched two ways — nothing.")]),
        ])
    finally:
        bus._callbacks[:] = [cb for cb in bus._callbacks
                             if getattr(cb, "__self__", None) is not seen]

    rounds = [e for e in seen if e.event_type in (
        ProcessEventType.CONTINUATION_START, ProcessEventType.CONTINUATION_COMPLETE)]
    assert [e.event_type for e in rounds] == [
        ProcessEventType.CONTINUATION_START, ProcessEventType.CONTINUATION_COMPLETE] * 3
    assert rounds[1].data == {"tokens_in": 1200, "tokens_out": 94,
                              "cache_read": 7005, "cache_creation": 0}
    assert rounds[5].detail == "thought-buffer nudge"
    # Tools are reported before the call that answers them starts.
    kinds = [e.event_type for e in seen]
    assert kinds.index(ProcessEventType.TOOL_INVOKED) < kinds.index(ProcessEventType.CONTINUATION_START)


def test_voluntary_record_suppresses_the_nudge(loop, store):
    """If the model already called the tool this set, don't ask again."""
    first = _reply("", tool_calls=[_record_call("Looked for the date — nothing.")])
    result, router = loop(first, scripted=[_reply("All done.")], task_type=TaskType.PULSE_ACTION)

    assert len(router.calls) == 1  # the normal continuation only; no nudge
    assert result.final_text == "All done."
    assert len(store.get_window()) == 1


def test_no_nudge_when_the_set_was_not_given_the_tool(loop):
    """Sealed passes and the delegate hand-build tool lists without it."""
    _, router = loop(
        _reply("phase output"),
        scripted=[],
        task_type=TaskType.PULSE_REFLECTIVE,
        tools=[{"name": "store_bridge_memory", "description": "x", "input_schema": {"type": "object"}}],
    )
    assert router.calls == []


def test_nudge_failure_returns_the_set_normally(loop):
    class ExplodingRouter(ScriptedRouter):
        def chat(self, **kwargs):
            raise RuntimeError("provider down")

    helper = ToolResponseHelper(
        llm_router=ExplodingRouter([]),
        system_prompt="sys",
        tools=get_tool_definitions(),
        task_type=TaskType.PULSE_ACTION,
    )
    result = helper.process_response(_reply("still fine"), history=[{"role": "user", "content": "hi"}])
    assert result.final_text == "still fine"


def test_nudge_fires_at_most_once_per_set(loop):
    """A nudge reply that itself needs no continuation ends the set; a
    second nudge is never sent."""
    _, router = loop(
        _reply("done"),
        scripted=[_reply("nothing to add")],
        task_type=TaskType.PULSE_ACTION,
    )
    assert sum(1 for c in router.calls
               if c["messages"][-1].get("content") == THOUGHT_BUFFER_NUDGE) == 1


# ---------------------------------------------------------------------------
# Empty first pass on a pulse (live-seen 2026-11-10: the reflective presence
# pass came back as a lone thinking block, the nudge took the set, and the
# reflection was an empty reply)
# ---------------------------------------------------------------------------

def _thinking_only():
    return LLMResponse(
        text="",
        success=True,
        provider=LLMProvider.ANTHROPIC,
        model="test-model",
        stop_reason="end_turn",
        tool_calls=[],
        raw_content=[{"type": "thinking", "thinking": "…", "signature": "s"}],
    )


def test_thinking_only_pulse_gets_recovery_before_the_nudge(loop, store):
    result, router = loop(
        _thinking_only(),
        scripted=[
            _reply("Reviewed the threads; nothing shifted."),
            _reply("", tool_calls=[_record_call("Checked intentions — none due.")]),
        ],
        task_type=TaskType.PULSE_REFLECTIVE,
    )

    assert len(router.calls) == 2
    recovery_msgs = router.calls[0]["messages"]
    assert recovery_msgs[-1] == {"role": "user", "content": EMPTY_FINAL_PULSE_NOTICE}
    # The empty response is not replayed into history.
    assert all(m["role"] == "user" for m in recovery_msgs)
    assert router.calls[1]["messages"][-1]["content"] == THOUGHT_BUFFER_NUDGE
    assert result.final_text == "Reviewed the threads; nothing shifted."
    assert [e.note for e in store.get_window()] == ["Checked intentions — none due."]


def test_recovery_on_a_pulse_can_run_tools(loop):
    search = ToolCall(id="toolu_s1", name="search_memories", input={"query": "x"})
    result, router = loop(
        _thinking_only(),
        scripted=[
            _reply("", tool_calls=[search]),
            _reply("Looked; done."),
            _reply("nothing closed"),
        ],
        task_type=TaskType.PULSE_ACTION,
    )
    assert result.final_text == "Looked; done."
    assert len(router.calls) == 3


def test_recovery_fires_once_then_the_set_closes(loop):
    result, router = loop(
        _thinking_only(),
        scripted=[_thinking_only(), _reply("nothing closed")],
        task_type=TaskType.PULSE_REFLECTIVE,
    )
    notices = [c["messages"][-1]["content"] for c in router.calls]
    assert notices == [EMPTY_FINAL_PULSE_NOTICE, THOUGHT_BUFFER_NUDGE]
    assert result.final_text == ""


def test_pass_one_empty_outside_a_pulse_is_not_recovered(loop):
    """Sealed passes (metacognition, self-model) may legitimately end
    silent on pass 1; only pulses get the pass-1 recovery."""
    _, router = loop(
        _thinking_only(),
        scripted=[],
        task_type=TaskType.SELF_MODEL,
        tools=[{"name": "update_memory_self_model", "description": "x",
                "input_schema": {"type": "object"}}],
    )
    assert router.calls == []
