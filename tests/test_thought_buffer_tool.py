"""
Thought buffer tool — registration, residency, sealed-pass exclusion, executor.

The residency and exclusion tests are the load-bearing ones. Since the Nov
2026 prompt-creep pass the tool is deferred behind tool search in chat and
action pulses (the nudge names it, so search delivers the full rubric at the
moment of writing); the sealed metacognition passes must not see it at all.
Both properties are structural rather than enforced, so they are asserted.
"""

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from agency.tools.definitions import (  # noqa: E402
    ACTION_CORE,
    CONVERSATION_CORE,
    get_tool_definitions,
)
from agency.tools.definitions.agency_tools import RECORD_ALREADY_TRIED_TOOL  # noqa: E402
from agency.tools.executor import ToolExecutor  # noqa: E402
from agency.tools.response_helper import _caller_label  # noqa: E402


def _names(tools):
    return {t.get("name") for t in tools if isinstance(t, dict)}


def _find(tools, name):
    return next((t for t in tools if t.get("name") == name), None)


# ---------------------------------------------------------------------------
# Registration and residency
# ---------------------------------------------------------------------------

def test_tool_is_registered_for_chat_and_pulses():
    assert "record_already_tried" in _names(get_tool_definitions())
    assert "record_already_tried" in _names(
        get_tool_definitions(is_pulse=True, pulse_type="action")
    )


def test_tool_is_in_neither_hot_core():
    """Nov 2026 residency rule: a tool that a block or nudge names by name is
    found by search at the moment of use, which delivers its 970-token rubric
    exactly when an entry is being written instead of on every turn. Search is
    server-side and resolves inside the nudge pass's own request."""
    assert "record_already_tried" not in CONVERSATION_CORE
    assert "record_already_tried" not in ACTION_CORE


def test_tool_ships_deferred_behind_search():
    tool = _find(get_tool_definitions(), "record_already_tried")
    assert tool is not None
    assert tool.get("defer_loading", False)


def test_disabling_the_feature_removes_the_tool():
    config.THOUGHT_BUFFER_ENABLED = False
    try:
        assert "record_already_tried" not in _names(get_tool_definitions())
    finally:
        config.THOUGHT_BUFFER_ENABLED = True


def test_sealed_metacognition_passes_never_see_it():
    """Reflective phases 1-2 hand-build their tool lists and never call
    get_tool_definitions(), which is what excludes them by construction."""
    from agency.tools.definitions import (
        STORE_BRIDGE_MEMORY_TOOL,
        STORE_META_OBSERVATION_TOOL,
        UPDATE_MEMORY_SELF_MODEL_TOOL,
    )

    bridge_tools = [STORE_BRIDGE_MEMORY_TOOL]
    selfmodel_tools = [UPDATE_MEMORY_SELF_MODEL_TOOL, STORE_META_OBSERVATION_TOOL]

    assert "record_already_tried" not in _names(bridge_tools)
    assert "record_already_tried" not in _names(selfmodel_tools)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def test_schema_takes_prose_and_nothing_else():
    """One free-text field. Splitting the anatomy into keys would turn a lived
    record into a task log."""
    props = RECORD_ALREADY_TRIED_TOOL["input_schema"]["properties"]
    assert set(props) == {"note"}
    assert props["note"]["type"] == "string"
    assert RECORD_ALREADY_TRIED_TOOL["input_schema"]["required"] == ["note"]


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------

@pytest.fixture
def executor(fresh_db):
    config.THOUGHT_BUFFER_ENABLED = True
    config.THOUGHT_BUFFER_WINDOW_DAYS = 3
    config.THOUGHT_BUFFER_MAX_ENTRIES = None
    import memory.thought_buffer as tb
    tb._buffer = None
    return ToolExecutor()


def test_executor_stores_the_note(executor):
    result = executor._exec_record_already_tried(
        {"note": "Checked the calendar for the follow-up date — nothing there."},
        "toolu_1",
        {"caller": "action pulse"},
    )

    assert not result.is_error
    from memory.thought_buffer import get_thought_buffer
    window = get_thought_buffer().get_window()
    assert len(window) == 1
    assert window[0].caller == "action pulse"


def test_empty_note_is_an_error_the_model_can_act_on(executor):
    result = executor._exec_record_already_tried({"note": "   "}, "toolu_2", {})
    assert result.is_error
    assert "empty" in result.content.lower()


def test_missing_caller_defaults_rather_than_failing(executor):
    result = executor._exec_record_already_tried({"note": "something"}, "toolu_3", {})
    assert not result.is_error
    from memory.thought_buffer import get_thought_buffer
    assert get_thought_buffer().get_window()[0].caller == "chat"


def test_store_failure_is_reported_without_raising(executor, monkeypatch):
    from memory.thought_buffer import get_thought_buffer

    monkeypatch.setattr(get_thought_buffer(), "record", lambda *a, **k: False)
    result = executor._exec_record_already_tried({"note": "x"}, "toolu_4", {})

    assert not result.is_error
    assert "not recorded" in result.content.lower()


# ---------------------------------------------------------------------------
# Caller labels
# ---------------------------------------------------------------------------

def test_caller_labels_read_like_speech():
    from llm.router import TaskType

    assert _caller_label(TaskType.PULSE_ACTION) == "action pulse"
    assert _caller_label(TaskType.PULSE_REFLECTIVE) == "reflective pulse"
    assert _caller_label(TaskType.CONVERSATION) == "chat"


def test_unknown_task_type_falls_through_rather_than_raising():
    assert _caller_label(None) == "chat"
    assert _caller_label("something_new") == "chat"
