"""
Track A, Phase 5 — Participant descriptions pipeline
(engine/participant_descriptions.py), latest-per-user storage reads
(core/database.py), RosterSource, and the ephemeral roster.

Headless: the single Opus synthesis call is a hand-rolled fake router
(the pipeline takes the router as a parameter); vector/narrative stores
and the cluster cache are patched to empty so no embeddings load.
"""

from tests.conftest import evict_core_stubs

evict_core_stubs()

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from engine.participant_descriptions import (  # noqa: E402
    PULSE_COUNTER_KEY,
    PULSE_GATE_N,
    _parse_participant_blocks,
    generate_participant_descriptions,
    should_run_this_pulse,
)


# ---------------------------------------------------------------------------
# Pulse gate arithmetic
# ---------------------------------------------------------------------------

def test_gate_counter_seeded_so_first_pulse_fires(fresh_db):
    # Fresh DB: counter defaults to N-1, first call increments to N → fires.
    assert PULSE_GATE_N == 3
    assert should_run_this_pulse(fresh_db) is True
    assert fresh_db.get_state(PULSE_COUNTER_KEY) == 3


def test_gate_fires_every_third_call(fresh_db):
    results = [should_run_this_pulse(fresh_db) for _ in range(6)]
    # Counter goes 3,4,5,6,7,8 → fires at 3 and 6.
    assert results == [True, False, False, True, False, False]
    assert fresh_db.get_state(PULSE_COUNTER_KEY) == 8


def test_gate_counter_advances_even_when_generation_fails(fresh_db):
    # The counter increments inside should_run_this_pulse, BEFORE any
    # generation work — a failed generation cycle still consumes its slot
    # and the next fire is a full N calls away (current, intended-enough
    # behavior: no retry-on-next-pulse semantics).
    assert should_run_this_pulse(fresh_db) is True
    # ... imagine generate_participant_descriptions() raised/returned 0 ...
    assert fresh_db.get_state(PULSE_COUNTER_KEY) == 3
    assert should_run_this_pulse(fresh_db) is False
    assert fresh_db.get_state(PULSE_COUNTER_KEY) == 4


def test_gate_respects_persisted_counter(fresh_db):
    fresh_db.set_state(PULSE_COUNTER_KEY, 0)
    assert should_run_this_pulse(fresh_db) is False  # counter → 1
    assert should_run_this_pulse(fresh_db) is False  # counter → 2
    assert should_run_this_pulse(fresh_db) is True   # counter → 3


# ---------------------------------------------------------------------------
# LLM output block parsing
# ---------------------------------------------------------------------------

def test_parse_well_formed_blocks_lowercases_usernames():
    text = (
        '<participant username="ALEX">\nAlex paragraph.\n</participant>\n'
        '<participant username="jordan">Jordan paragraph.</participant>'
    )
    assert _parse_participant_blocks(text) == [
        ("alex", "Alex paragraph."),
        ("jordan", "Jordan paragraph."),
    ]


def test_parse_malformed_blocks_dropped_silently():
    # Per-block fail-soft: malformed blocks are dropped with NO log line
    # anywhere in _parse_participant_blocks. That silence is asserted-as-
    # current-behavior here (a dropped paragraph is invisible until the
    # next gated cycle, ~3 days later) — flagged in the Phase 5 report as
    # a candidate for at least a log/ledger event, but "intended" is soft
    # enough that this stays a plain passing test rather than an xfail.
    text = (
        'preamble chatter the model was told not to write\n'
        '<participant username="good">A real paragraph.</participant>\n'
        '<participant>missing username attr</participant>\n'   # no username
        '<participant username="empty">   </participant>\n'    # blank body
        '<participant username="unclosed">lost at end of text\n'  # no close
    )
    assert _parse_participant_blocks(text) == [("good", "A real paragraph.")]


def test_parse_unclosed_block_swallows_next_block():
    # Sharper edge of the same fail-soft: the regex is non-greedy DOTALL,
    # so an UNCLOSED block followed by more blocks doesn't get dropped —
    # it matches through to the NEXT '</participant>' and stores the
    # intervening text (including the next block's open tag) as the
    # paragraph. Current behavior, pinned so a future fix is a conscious
    # change: one corrupted paragraph, the swallowed block lost.
    text = (
        '<participant username="unclosed">my paragraph got cut\n'
        '<participant username="victim">a fine paragraph</participant>\n'
        '<participant username="after">still parsed</participant>'
    )
    parsed = _parse_participant_blocks(text)
    assert [u for u, _ in parsed] == ["unclosed", "after"]
    corrupted = dict(parsed)["unclosed"]
    assert 'username="victim"' in corrupted  # swallowed the next open tag


def test_parse_empty_and_none_input():
    assert _parse_participant_blocks("") == []
    assert _parse_participant_blocks(None) == []


# ---------------------------------------------------------------------------
# generate_participant_descriptions (fakes for every heavy dependency)
# ---------------------------------------------------------------------------

@pytest.fixture
def roster():
    from memory import ephemeral_roster

    ephemeral_roster.clear()
    yield ephemeral_roster
    ephemeral_roster.clear()


@pytest.fixture
def quiet_retrieval(monkeypatch):
    """Empty vector/narrative stores and a cold cluster cache: the
    pipeline should degrade to thin participant blocks, not crash."""
    import engine.cluster_cache as cluster_cache
    import memory.narrative_store as narrative_store
    import memory.vector_store as vector_store

    class _EmptyVS:
        def search(self, query, limit=8, min_score=0.0, dry_run=False,
                   **kwargs):
            return []

    class _EmptyNS:
        def search(self, query, candidates=3, **kwargs):
            return []

    monkeypatch.setattr(vector_store, "get_vector_store", lambda: _EmptyVS())
    monkeypatch.setattr(
        narrative_store, "get_narrative_store", lambda: _EmptyNS())
    # Non-"ok" status → _load_cluster_context returns ({}, {}).
    monkeypatch.setattr(
        cluster_cache, "get_cached",
        lambda: SimpleNamespace(status="insufficient_data"))


class FakeChatRouter:
    def __init__(self, text="", success=True, error=None):
        self.text = text
        self.success = success
        self.error = error
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            success=self.success, text=self.text, error=self.error)


def test_generate_writes_paragraphs_for_roster(
    fresh_db, roster, quiet_retrieval
):
    roster.note_speech("alex")
    roster.note_speech("jordan")

    router = FakeChatRouter(
        text=(
            '<participant username="ALEX">Alex, whom I know well.'
            "</participant>\n"
            '<participant username="jordan">Jordan, newer to me.</participant>'
        )
    )
    written = generate_participant_descriptions(fresh_db, router)

    assert written == 2
    assert len(router.calls) == 1
    stored = fresh_db.get_latest_participant_descriptions(["alex", "jordan"])
    # Usernames stored lowercased even when the LLM shouted.
    assert stored == {
        "alex": "Alex, whom I know well.",
        "jordan": "Jordan, newer to me.",
    }


def test_writer_is_not_shown_its_previous_paragraph(
    fresh_db, roster, quiet_retrieval
):
    # The paragraph is written fresh each cycle. A fact that has since been
    # corrected must not reach the writer through its own last paragraph:
    # the memories it is handed have already had the stale record removed,
    # and the old paragraph would carry it straight back in.
    roster.note_speech("alex")
    _insert_desc(fresh_db, "alex", "Alex works at Acme and has for years.",
                 "2026-01-01 03:00:00")

    router = FakeChatRouter(
        text='<participant username="alex">Alex, as I know him now.'
             "</participant>")
    assert generate_participant_descriptions(fresh_db, router) == 1

    sent = router.calls[0]
    prompt = sent["messages"][0]["content"]
    assert 'username="alex"' in prompt
    assert "Acme" not in prompt
    assert "previous" not in prompt.lower()
    assert "previous paragraph" not in sent["system_prompt"].lower()
    # The stored paragraph is replaced, not built upon.
    assert fresh_db.get_latest_participant_descriptions(["alex"]) == {
        "alex": "Alex, as I know him now."}


def test_generate_empty_roster_is_noop(fresh_db, roster, quiet_retrieval):
    router = FakeChatRouter(text="should never be called")
    assert generate_participant_descriptions(fresh_db, router) == 0
    assert router.calls == []


def test_generate_llm_failure_writes_nothing(
    fresh_db, roster, quiet_retrieval
):
    roster.note_speech("alex")
    router = FakeChatRouter(success=False, error="rate limited")
    assert generate_participant_descriptions(fresh_db, router) == 0
    assert fresh_db.get_latest_participant_descriptions(["alex"]) == {}


def test_generate_malformed_block_partially_written(
    fresh_db, roster, quiet_retrieval
):
    roster.note_speech("alex")
    roster.note_speech("jordan")
    router = FakeChatRouter(
        text=(
            '<participant username="alex">Good paragraph.</participant>\n'
            '<participant username="jordan">never closed...'
        )
    )
    # The malformed jordan block is silently dropped; alex still lands.
    assert generate_participant_descriptions(fresh_db, router) == 1
    stored = fresh_db.get_latest_participant_descriptions(["alex", "jordan"])
    assert stored == {"alex": "Good paragraph."}


# ---------------------------------------------------------------------------
# Latest-per-user read (core/database.py MAX(generated_at) self-join)
# ---------------------------------------------------------------------------

def _insert_desc(db, username, paragraph, generated_at):
    db.execute(
        "INSERT INTO participant_descriptions "
        "(username, paragraph, generated_at) VALUES (?, ?, ?)",
        (username, paragraph, generated_at),
    )


def test_latest_per_user_picks_newest_and_omits_missing(fresh_db):
    _insert_desc(fresh_db, "alex", "old alex", "2026-07-01 03:00:00")
    _insert_desc(fresh_db, "alex", "new alex", "2026-07-28 03:00:00")
    _insert_desc(fresh_db, "jordan", "only jordan", "2026-07-10 03:00:00")

    result = fresh_db.get_latest_participant_descriptions(
        ["alex", "jordan", "ghost"])
    assert result == {"alex": "new alex", "jordan": "only jordan"}
    # Unrequested users never leak in; empty input short-circuits.
    assert "ghost" not in result
    assert fresh_db.get_latest_participant_descriptions([]) == {}


def test_latest_per_user_same_second_double_insert_is_ambiguous(fresh_db):
    # generated_at has second granularity (DEFAULT CURRENT_TIMESTAMP), so
    # two appends within one second tie on MAX(generated_at): the
    # self-join returns BOTH rows and the dict comprehension keeps
    # whichever the scan yields last. In practice SQLite walks the table
    # in rowid order, so the later insert wins — but that is a plan
    # detail, not a contract, so this test pins only the safe invariant:
    # exactly one paragraph comes back and it is one of the tied pair.
    _insert_desc(fresh_db, "alex", "first write", "2026-07-29 03:00:00")
    _insert_desc(fresh_db, "alex", "second write", "2026-07-29 03:00:00")

    result = fresh_db.get_latest_participant_descriptions(["alex"])
    assert set(result) == {"alex"}
    assert result["alex"] in {"first write", "second write"}


# ---------------------------------------------------------------------------
# RosterSource (prompt block from roster + latest paragraphs)
# ---------------------------------------------------------------------------

def test_roster_source_empty_roster_returns_none(fresh_db, roster):
    from prompt_builder.sources.roster_source import RosterSource

    assert RosterSource().get_context("hi", {}) is None


def test_roster_source_no_paragraphs_returns_none(fresh_db, roster):
    from prompt_builder.sources.roster_source import RosterSource

    roster.note_speech("alex")
    assert RosterSource().get_context("hi", {}) is None


def test_roster_source_emits_slot_order_and_skips_missing(fresh_db, roster):
    from prompt_builder.sources.roster_source import RosterSource

    # Slot order is first-speech order: jordan then alex; newperson has no
    # paragraph yet and is silently skipped (documented contract: new
    # participants are invisible here until the next gated cycle).
    roster.note_speech("jordan")
    roster.note_speech("alex")
    roster.note_speech("newperson")
    _insert_desc(fresh_db, "alex", "alex paragraph", "2026-07-28 03:00:00")
    _insert_desc(fresh_db, "jordan", "jordan paragraph", "2026-07-28 03:00:00")

    blk = RosterSource().get_context("hi", {})
    assert blk is not None
    content = blk.content
    assert content.startswith("<roster>")
    assert 'username="jordan"' in content and 'username="alex"' in content
    # The written-on stamp: the cue to doubt a days-old paragraph.
    assert 'username="alex" written="2026-07-28"' in content
    assert "newperson" not in content
    # Slot order preserved (jordan spoke first).
    assert content.index('username="jordan"') < content.index('username="alex"')
    from prompt_builder.sources.base import SourcePriority
    assert blk.priority == SourcePriority.ROSTER


# ---------------------------------------------------------------------------
# Ephemeral roster mechanics
# ---------------------------------------------------------------------------

def test_roster_slot_stability_for_existing_members(roster):
    roster.note_speech("a")
    roster.note_speech("b")
    roster.note_speech("a")  # speaking again keeps the original slot
    assert roster.current() == ["a", "b"]


def test_roster_fifo_eviction_at_capacity(roster):
    for name in ["a", "b", "c", "d", "e"]:
        roster.note_speech(name)
    assert roster.current() == ["a", "b", "c", "d", "e"]

    roster.note_speech("f")
    assert roster.current() == ["b", "c", "d", "e", "f"]


def test_roster_eviction_ignores_recency_of_speech(roster):
    # Current behavior, asserted deliberately: eviction is FIFO on FIRST
    # speech, not last. 'a' speaks first, stays active (speaks again just
    # before 'f' joins), and is STILL the one evicted — the roster can
    # drop the most recently active speaker in the room.
    for name in ["a", "b", "c", "d", "e"]:
        roster.note_speech(name)
    roster.note_speech("a")  # most recent speaker, slot unchanged
    roster.note_speech("f")
    assert "a" not in roster.current()
    assert roster.current() == ["b", "c", "d", "e", "f"]


def test_roster_empty_username_noop_and_clear(roster):
    roster.note_speech("")
    roster.note_speech(None)
    assert roster.current() == []

    roster.note_speech("a")
    # current() returns a copy — mutating it doesn't touch the roster.
    snapshot = roster.current()
    snapshot.append("intruder")
    assert roster.current() == ["a"]

    roster.clear()
    assert roster.current() == []
