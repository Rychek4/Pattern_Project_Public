"""
The model lines in <temporal_context>: which model is answering this turn, at
what effort, and where its training data ends.

What is pinned here is the contract, not the wording alone:
- every selectable model states its cutoff explicitly (a date or None), so
  adding a model is a visible decision rather than a silent "not on record";
- a missing fact is said to be missing, never filled in;
- a prompt built for a pulse names the pulse's model, not the conversation's;
- a caller that sends outside the router supplies its own facts;
- the lines can fail without taking the clock down with them.

Headless: no LLM, no network. The router is replaced by a fake module so the
tests do not depend on which llm.* stubs earlier suites left in sys.modules
(resolution itself is pinned in tests/test_provider_routing.py).
"""

from tests.conftest import evict_core_stubs

evict_core_stubs()

import re  # noqa: E402
import sys  # noqa: E402
import types  # noqa: E402
from enum import Enum  # noqa: E402

import pytest  # noqa: E402

import config  # noqa: E402
import prompt_builder.sources.temporal as temporal_mod  # noqa: E402
from prompt_builder.sources.temporal import (  # noqa: E402
    TemporalSource,
    format_model_lines,
)


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

_YEAR_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def test_every_selectable_model_states_its_cutoff():
    for row in config.SELECTABLE_MODELS:
        assert "training_cutoff" in row, (
            f"{row['id']}: add training_cutoff — the provider's published "
            f"date as 'YYYY-MM', or None if it is not on record")
        training = row["training_cutoff"]
        assert training is None or _YEAR_MONTH.match(training), row["id"]

        reliable = row.get("reliable_cutoff")
        if reliable is not None:
            assert _YEAR_MONTH.match(reliable), row["id"]
            # Only recorded where it is EARLIER; "YYYY-MM" sorts as text.
            assert training is not None and reliable < training, row["id"]


def test_claude_rows_all_carry_a_date():
    """Anthropic publishes a cutoff for every model, so a Claude row without
    one is an omission. (Gemini rows may be None: see the config comment.)"""
    for row in config.SELECTABLE_MODELS:
        if row["id"].startswith("claude-"):
            assert row["training_cutoff"], row["id"]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _facts(**over):
    base = {"id": "claude-opus-5-5", "label": "Opus 5.5", "effort": "high",
            "training_cutoff": "2026-06", "reliable_cutoff": None}
    return {**base, **over}


def test_lines_for_a_model_with_one_cutoff():
    assert format_model_lines(_facts()) == [
        "Running on: Opus 5.5 (claude-opus-5-5), effort high",
        "Training data ends: June 2026",
    ]


def test_an_earlier_reliable_date_is_shown_beside_the_cutoff():
    lines = format_model_lines(_facts(
        id="claude-sonnet-4-6", label="Sonnet 4.6",
        training_cutoff="2026-01", reliable_cutoff="2025-08"))
    assert lines[1] == "Training data ends: January 2026 (reliable through August 2025)"


def test_missing_facts_are_stated_or_left_out_never_invented():
    lines = format_model_lines(_facts(
        id="gemini-3.1-flash-live-preview", label="gemini-3.1-flash-live-preview",
        effort=None, training_cutoff=None))
    assert lines == [
        "Running on: gemini-3.1-flash-live-preview",   # no label twice, no effort
        "Training data ends: not on record",
    ]


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

class _TaskType(Enum):
    CONVERSATION = "conversation"
    PULSE_ACTION = "pulse_action"


@pytest.fixture
def fake_router(monkeypatch, fresh_db):
    """A stand-in llm.router that records the task type it was asked about.
    fresh_db: the temporal tracker reads session history for the clock lines."""
    asked = []

    class _Router:
        def answering_model_facts(self, task_type):
            asked.append(task_type)
            return _facts(label=f"model-for-{task_type.value}")

    mod = types.ModuleType("llm.router")
    mod.TaskType = _TaskType
    mod.get_llm_router = lambda: _Router()
    monkeypatch.setitem(sys.modules, "llm.router", mod)
    monkeypatch.setattr("core.temporal._tracker", None)
    return asked


def _block(session_context):
    return TemporalSource().get_context("hello", session_context)


def test_block_carries_the_model_lines_next_to_the_clock(fake_router):
    block = _block({})
    assert block.placement == "live_message"   # volatile: never in the cached prefix
    lines = block.content.split("\n")
    assert "  Running on: model-for-conversation (claude-opus-5-5), effort high" in lines
    assert "  Training data ends: June 2026" in lines
    assert any(line.startswith("  Exact time:") for line in lines)
    assert fake_router == [_TaskType.CONVERSATION]   # absent task_type = conversation


def test_block_names_the_model_for_the_task_type_it_was_built_for(fake_router):
    block = _block({"task_type": _TaskType.PULSE_ACTION})
    assert "Running on: model-for-pulse_action" in block.content
    assert fake_router == [_TaskType.PULSE_ACTION]


def test_a_caller_outside_the_router_supplies_its_own_facts(fake_router):
    block = _block({"answering_model_facts": _facts(
        id="gemini-live", label="gemini-live", effort=None, training_cutoff=None)})
    assert "  Running on: gemini-live" in block.content.split("\n")
    assert "Training data ends: not on record" in block.content
    assert fake_router == []   # the router was not consulted


def test_a_failure_in_the_model_lines_does_not_cost_the_clock(fake_router, monkeypatch):
    def boom():
        raise RuntimeError("router down")
    monkeypatch.setattr(sys.modules["llm.router"], "get_llm_router", boom)
    warnings = []
    monkeypatch.setattr(temporal_mod, "log_warning", lambda m, *a, **k: warnings.append(m))

    block = _block({})
    assert "Exact time:" in block.content
    assert "Running on" not in block.content
    assert warnings and "router down" in warnings[0]   # dropped loudly, not silently
