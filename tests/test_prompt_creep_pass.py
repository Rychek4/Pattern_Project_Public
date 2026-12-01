"""
The Nov 2026 prompt-creep pass (docs/reference/PROMPT_CONTRACTS.md).

Each test pins one decision from that pass so a later edit cannot quietly
undo it: what left the prompt, where it went, and the one ordering habit
the engine now keeps.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402


# ---------------------------------------------------------------------------
# tool_stance: three paragraphs gone, the core rule untouched
# ---------------------------------------------------------------------------

def test_tool_stance_dropped_household_whisper_and_delegate(monkeypatch):
    from prompt_builder.sources.tool_stance import TOOL_STANCE_TEMPLATE, ToolStanceSource
    assert "members of the household" not in TOOL_STANCE_TEMPLATE
    assert "<private from" not in TOOL_STANCE_TEMPLATE
    assert "privacy boundary" not in TOOL_STANCE_TEMPLATE
    # The core rule and its lists stay word for word.
    assert "CORE RULE: When uncertain, search first" in TOOL_STANCE_TEMPLATE
    assert "write a note" in TOOL_STANCE_TEMPLATE
    monkeypatch.setattr(config, "DELEGATION_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "TOOL_SEARCH_ENABLED", True, raising=False)
    content = ToolStanceSource().get_context("hi", {"current_user": "alex"}).content
    assert "mode \"read\" sends it as eyes only" not in content
    assert "a browsing sub-agent (delegate_task)" in content


# ---------------------------------------------------------------------------
# Action pulse prompt: trimmed, Bluesky gone, anchors named
# ---------------------------------------------------------------------------

def test_action_pulse_prompt_trimmed():
    from agency.system_pulse import get_action_pulse_prompt
    text = get_action_pulse_prompt()
    for gone in ("Bluesky", "Reddit", "small artifact", "manage_fetch_domains",
                 "A note on public surfaces"):
        assert gone not in text, gone
    assert "manage_anchors (bearings never expire" in text
    assert "About your own identity out there" in text
    assert text.rstrip().endswith("This moment is yours.")


def test_public_surfaces_rule_is_seeded_into_core_memory(fresh_db):
    rows = fresh_db.execute(
        "SELECT content, category FROM core_memories WHERE content LIKE 'Public surfaces (the blog%'",
        fetch=True,
    )
    assert len(rows) == 1
    assert rows[0]["category"] == "relationship"
    # Idempotent: re-running the seed adds nothing.
    from core.database import PUBLIC_SURFACES_SEED_SQL
    with fresh_db.get_connection() as conn:
        conn.executescript(PUBLIC_SURFACES_SEED_SQL)
    rows = fresh_db.execute(
        "SELECT COUNT(*) AS n FROM core_memories WHERE content LIKE 'Public surfaces (the blog%'",
        fetch=True,
    )
    assert rows[0]["n"] == 1


# ---------------------------------------------------------------------------
# Bearings review on the action pulse
# ---------------------------------------------------------------------------

def test_bearings_review_lists_only_settled_anchors(fresh_db, monkeypatch):
    from core import anchors as A
    from agency.bearings_briefing import BearingsReviewProvider, settled_anchors

    now = datetime(2026, 11, 9, 12, 0)
    monkeypatch.setattr(config, "BEARINGS_REVIEW_SETTLED_DAYS", 30, raising=False)
    fresh_db.execute("DELETE FROM calendar_anchors")
    for label, start, end, kind in [
        ("old point", "2026-08-01", None, "point"),          # 100 days ago: settled
        ("recent point", "2026-10-20", None, "point"),       # 20 days ago: not yet
        ("closed state", "2026-07-01", "2026-09-01", "state"),  # ended 69 days ago: settled
        ("open state", "2026-01-23", None, "state"),         # still open: never
        ("future point", "2026-12-25", None, "point"),
    ]:
        fresh_db.execute(
            "INSERT INTO calendar_anchors (label, start_date, end_date, kind, certainty, created_at, created_by) "
            "VALUES (?, ?, ?, ?, 'fixed', ?, 'test')",
            (label, start, end, kind, now.isoformat()),
        )
    settled = settled_anchors(now, 30)
    labels = [line for _, line in settled]
    assert any("old point" in l for l in labels)
    assert any("closed state" in l for l in labels)
    assert not any("recent point" in l or "open state" in l or "future point" in l for l in labels)

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("agency.bearings_briefing.datetime", _Now)
    block = BearingsReviewProvider().collect()
    assert block is not None and block.text.startswith("<bearings_review>")
    assert "manage_anchors" in block.text
    assert block.text.endswith("</bearings_review>\n\n")

    fresh_db.execute("DELETE FROM calendar_anchors")
    assert BearingsReviewProvider().collect() is None


# ---------------------------------------------------------------------------
# The live message: context above, the message last
# ---------------------------------------------------------------------------

def _compose(message, assembled, **kw):
    from engine.chat_engine import ChatEngine
    fake_self = SimpleNamespace(_recalled_image_blocks=ChatEngine._recalled_image_blocks)
    ChatEngine._compose_live_message(fake_self, message, assembled, **kw)
    return message


def test_live_message_puts_the_human_last_for_text():
    assembled = SimpleNamespace(live_message_context="<temporal_context>now</temporal_context>")
    msg = _compose({"role": "user", "content": "Alex: hello"}, assembled,
                   relevant_memories="<relevant_memories>m</relevant_memories>")
    text = msg["content"]
    assert text.endswith("Alex: hello")
    assert text.index("<relevant_memories>") < text.index("<temporal_context>") < text.index("Alex: hello")


def test_live_message_puts_the_human_last_with_images():
    img = SimpleNamespace(to_api_format=lambda: {"type": "image", "source": {"data": "x"}})
    entry = SimpleNamespace(image=img, source_type="screenshot", description="the walk",
                            created_at=datetime.now() - timedelta(days=3))
    assembled = SimpleNamespace(live_message_context="<curiosity>c</curiosity>")
    human = [{"type": "text", "text": "[image #7]"}, {"type": "image", "source": {"data": "h"}},
             {"type": "text", "text": "Alex: look"}]
    msg = _compose({"role": "user", "content": list(human)}, assembled,
                   relevant_memories="<relevant_memories>m</relevant_memories>",
                   memory_images=[entry])
    content = msg["content"]
    assert content[0] == {"type": "text", "text": "<recalled_visual_memories>"}
    assert content[-3:] == human
    joined = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    assert joined.index("<relevant_memories>") < joined.index("<curiosity>") < joined.index("Alex: look")


def test_live_message_with_nothing_to_add_is_untouched():
    assembled = SimpleNamespace(live_message_context="")
    msg = _compose({"role": "user", "content": "Alex: hello"}, assembled)
    assert msg["content"] == "Alex: hello"


# ---------------------------------------------------------------------------
# Images: warmth flushed with the injected set after extraction
# ---------------------------------------------------------------------------

def test_reset_visual_recall_flushes_warmth_of_image_memories():
    from memory.warmth_cache import WarmthCache
    cache = WarmthCache()
    cache.set_retrieval_warmth([1, 2, 3])
    assert cache.clear_warmth_for({2, 99}) == 1
    assert cache.get_warmth(2) == 0.0 and cache.get_warmth(1) > 0


def test_semantic_source_reset_visual_recall_clears_both_sets():
    from prompt_builder.sources.semantic_memory import SemanticMemorySource
    src = SemanticMemorySource.__new__(SemanticMemorySource)
    from memory.warmth_cache import WarmthCache
    src._warmth_cache = WarmthCache()
    src._injected_image_ids = {10}
    src._injected_image_memory_ids = {5}
    src._warmth_cache.set_retrieval_warmth([5, 6])
    assert src.reset_visual_recall() == 1
    assert src._injected_image_ids == set() and src._injected_image_memory_ids == set()
    assert src._warmth_cache.get_warmth(5) == 0.0 and src._warmth_cache.get_warmth(6) > 0


# ---------------------------------------------------------------------------
# Roster: dated read
# ---------------------------------------------------------------------------

def test_dated_roster_read_carries_generated_at(fresh_db):
    fresh_db.execute(
        "INSERT INTO participant_descriptions (username, paragraph, generated_at) VALUES (?, ?, ?)",
        ("alex", "a paragraph", "2026-11-05 03:10:00"),
    )
    dated = fresh_db.get_latest_participant_descriptions_dated(["alex"])
    assert dated == {"alex": ("a paragraph", "2026-11-05 03:10:00")}
    assert fresh_db.get_latest_participant_descriptions(["alex"]) == {"alex": "a paragraph"}


def test_synthesis_prompt_writes_the_person_not_the_news():
    from engine.participant_descriptions import SYNTHESIS_SYSTEM_PROMPT
    assert "never the news" in SYNTHESIS_SYSTEM_PROMPT
    assert "at most 150 words" in SYNTHESIS_SYSTEM_PROMPT
    assert "the present moment" not in SYNTHESIS_SYSTEM_PROMPT
