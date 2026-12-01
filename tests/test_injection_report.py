"""engine/injection_report.py — which insertions a round actually delivered.

Green is checked, never assumed: a block counts only if it has content;
recall counts only if the caller passed it to the live message.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.briefing import BriefingBlock  # noqa: E402
from engine.injection_report import build_injection_report  # noqa: E402
from prompt_builder.sources.base import ContextBlock  # noqa: E402

ROSTER = ["directive", "core_memory", "temporal", "semantic_memory",
          "region_page", "memory_walk"]


def _assembled(blocks=(), meta=None):
    ctx = {"relevant_memories_metadata": meta} if meta is not None else {}
    return SimpleNamespace(context_blocks=list(blocks), session_context=ctx)


def test_roster_is_full_list_and_fired_is_only_delivered_blocks():
    a = _assembled([ContextBlock("core_memory", "x", 10),
                    ContextBlock("temporal", "   ", 30)])
    r = build_injection_report(a, ROSTER)
    assert r["all"] == ROSTER
    assert r["fired"] == ["core_memory"]  # whitespace-only temporal is not delivered


def test_hidden_directive_counts():
    a = _assembled([ContextBlock("directive", "do x", 1, metadata={"hidden": True})])
    assert build_injection_report(a, ROSTER)["fired"] == ["directive"]


def test_recall_counts_only_when_delivered():
    a = _assembled(meta={"memory_count": 3})
    assert build_injection_report(a, ROSTER)["fired"] == []
    r = build_injection_report(a, ROSTER, relevant_memories="<relevant_memories/>")
    assert r["fired"] == ["semantic_memory"]


def test_walk_only_recall_lights_walk_not_recall():
    a = _assembled(meta={"walk_moments": 1, "walk_singles": 0})
    r = build_injection_report(a, ROSTER, relevant_memories="walk text")
    assert r["fired"] == ["memory_walk"]


def test_recall_plus_walk():
    a = _assembled(meta={"memory_count": 2, "walk_moments": 0, "walk_singles": 2})
    r = build_injection_report(a, ROSTER, relevant_memories="both")
    assert r["fired"] == ["semantic_memory", "memory_walk"]


def test_images_and_briefings():
    r = build_injection_report(
        _assembled(), ROSTER,
        memory_images=[object()], images_enabled=True,
        briefing_providers=["watches", "desk"],
        briefing_blocks=[BriefingBlock(provider="desk", text="<desk/>")],
    )
    assert r["all"][-3:] == ["recalled_images", "briefing:watches", "briefing:desk"]
    assert r["fired"] == ["recalled_images", "briefing:desk"]


def test_no_briefing_chips_off_action_pulse():
    r = build_injection_report(_assembled(), ROSTER)
    assert not any(n.startswith("briefing:") for n in r["all"])


def test_unregistered_fired_source_is_appended_not_dropped():
    r = build_injection_report(_assembled([ContextBlock("newcomer", "x", 99)]), ROSTER)
    assert r["all"][-1] == "newcomer" and r["fired"] == ["newcomer"]
