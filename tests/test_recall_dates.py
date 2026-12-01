"""
Dates on recalled memories.

What the model is shown, at each place a date belongs in the recall
insertion: the framing sentence, a top-level fact, a top-level episode, a
scene header, and a walk single. The date is content_changed_at (when the
content was recorded or last revised), never source_timestamp (when it was
last said), and it is a calendar day, never the fuzzy relative scale.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.temporal import format_calendar_date  # noqa: E402
from prompt_builder.sources.semantic_memory import (  # noqa: E402
    RECALL_FRAMING, Scene, SemanticMemorySource,
)
from tests.test_retrieval_scoring import make_memory, make_result  # noqa: E402

NOW = datetime.now()
RECORDED = NOW - timedelta(days=77)     # past the fuzzy scale's two months
SAID_AGAIN = NOW - timedelta(days=2)    # a later restatement


def formatter():
    src = SemanticMemorySource.__new__(SemanticMemorySource)
    src.promotion_threshold = 99.0
    return src


def recorded_then_restated(mem_id, category, content, batch_id=None):
    return make_memory(
        mem_id, memory_category=category, content=content, batch_id=batch_id,
        source_timestamp=SAID_AGAIN, content_changed_at=RECORDED)


def test_calendar_date_shows_the_year_only_for_another_year():
    this_year = datetime(NOW.year, 9, 4)
    assert format_calendar_date(this_year) == "Sep 4"
    assert format_calendar_date(datetime(NOW.year - 1, 3, 2)) == f"Mar 2, {NOW.year - 1}"


def test_standard_layout_dates_facts_and_episodes_alike():
    fact = recorded_then_restated(1, "factual", "Jordan's car is in the shop until Friday")
    episode = recorded_then_restated(2, "episodic", "I helped Jordan compare repair quotes")
    lines = formatter()._format_standard(
        [make_result(episode, 0.6)], [make_result(fact, 0.7)], [])

    date = format_calendar_date(RECORDED)
    assert f"- Jordan's car is in the shop until Friday ({date})" in lines
    assert f"- I helped Jordan compare repair quotes ({date})" in lines
    # Not the day it was last said, and not the fuzzy scale.
    text = "\n".join(lines)
    assert format_calendar_date(SAID_AGAIN) not in text
    assert "ago" not in text


def test_scene_layout_dates_the_header_and_the_top_level_lines():
    older = make_memory(1, batch_id="b1", content="member one",
                        content_changed_at=RECORDED - timedelta(days=1))
    newer = make_memory(2, batch_id="b1", content="member two",
                        memory_category="factual", content_changed_at=RECORDED)
    scene = Scene(
        batch_id="b1", narrative="Jordan's car broke down and we worked out the repair.",
        members=[make_result(older, 0.9), make_result(newer, 0.6)],
        peak_score=0.9)
    solo = recorded_then_restated(3, "factual", "Jordan has the car back")

    lines = formatter()._format_with_scenes([scene], [make_result(solo, 0.5)], [])

    # One date on the header, the newest among the members.
    assert f"[Scene, {format_calendar_date(RECORDED)} — Jordan's car broke down and we worked out the repair.]" in lines
    # Members carry none of their own; the header covers them.
    assert "  - member one" in lines
    assert "  - member two" in lines
    # A memory outside the scene is dated like any other line.
    assert f"- Jordan has the car back ({format_calendar_date(RECORDED)})" in lines


def test_framing_says_what_the_date_is_and_leaves_the_judgment_to_the_reader():
    lines = formatter()._format_standard(
        [], [make_result(recorded_then_restated(1, "factual", "x"), 0.5)], [])
    assert lines[1] == RECALL_FRAMING
    assert "more likely to be current" in RECALL_FRAMING
    # The sentence it replaced pointed the reader at the older record.
    assert "later memories may update" not in "\n".join(lines)


def test_walk_single_shows_when_it_was_recorded():
    from prompt_builder.sources.walk_context import WalkContextSource

    mem = recorded_then_restated(9, "factual", "Jordan's car had the same fault two winters ago")
    source = WalkContextSource.__new__(WalkContextSource)
    block = source._format([], [(SimpleNamespace(route="resembles"), mem)])

    assert (f"- [resembles] Jordan's car had the same fault two winters ago "
            f"({format_calendar_date(RECORDED)})") in block.content
    assert format_calendar_date(SAID_AGAIN) not in block.content


def test_no_scene_layout_heads_episodes_without_calling_them_recent():
    episode = recorded_then_restated(2, "episodic", "I helped Jordan compare repair quotes")
    lines = formatter()._format_standard([make_result(episode, 0.6)], [], [])
    assert "What happened:" in lines
    assert "Recent experiences:" not in lines


def test_explore_tool_dates_facts_and_episodes_alike():
    from agency.commands.handlers.memory_search import MemorySearchHandler

    seed = make_memory(1, content="Jordan's car repair")
    fact = recorded_then_restated(2, "factual", "Jordan is borrowing a car until Friday")
    episode = recorded_then_restated(3, "episodic", "I helped Jordan plan the week without a car")
    result = SimpleNamespace(data={
        "seed_memory": seed,
        "results": [
            SimpleNamespace(memory=fact, tier="closely_connected"),
            SimpleNamespace(memory=episode, tier="closely_connected"),
        ],
    })

    handler = MemorySearchHandler.__new__(MemorySearchHandler)
    text = handler._format_explore_result(result)

    date = format_calendar_date(RECORDED)
    assert f"- [memory #2] Jordan is borrowing a car until Friday ({date})" in text
    assert f"- [memory #3] I helped Jordan plan the week without a car ({date})" in text
    assert format_calendar_date(SAID_AGAIN) not in text
    assert "ago" not in text


def test_search_tool_shows_the_same_date_as_recall():
    from agency.commands.handlers.memory_search import MemorySearchHandler

    fact = recorded_then_restated(2, "factual", "Jordan is borrowing a car until Friday")
    result = SimpleNamespace(data={"results": [make_result(fact, 0.52)]})

    handler = MemorySearchHandler.__new__(MemorySearchHandler)
    text = handler._format_search_result(result)

    assert text == (
        f"  - [memory #2] [memory] Jordan is borrowing a car until Friday "
        f"({format_calendar_date(RECORDED)}) [relevance: 0.52]")


def test_the_clock_line_states_the_year():
    """A date on a memory drops the current year, and so does every history
    stamp, so the clock line is the only place the prompt says what year it
    is. Without it "Sep 4, 2025" cannot be placed against today."""
    from core.temporal import format_semantic_current_time
    assert format_semantic_current_time(datetime(2026, 11, 13, 16, 3)) == \
        "Friday Afternoon. Mid November 2026."
