"""
Temporal Bearings v1 — stages 1, 2 and 5: the store, admission, and the block.

Covers:
- round-tripping stored anchors into bearings
- validation, including the boundary-verb collision promoted from a
  documentation guideline to an enforced invariant
- closing a state by update rather than remove
- the general (computed) anchor set: floating holidays, the admission window,
  the year boundary, and the shared season boundary
- the block: two lists, chronological within each, semi-stable system placement
"""

from datetime import datetime

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from core.bearings import KIND_POINT, KIND_STATE, render_anchor, select_boundary  # noqa: E402

NOW = datetime(2026, 8, 25, 9, 0)


# An invented calendar: the schema ships with no anchors, so the tests bring
# their own. Dates are chosen to exercise states, points, a timed point, a
# nested state/point pair and both sides of NOW.
SAMPLE_ANCHORS = [
    ("the first conversation", "2026-01-23", None, "state"),
    ("conference trip", "2026-04-08", "2026-04-16", "state"),
    ("the cup semifinal", "2026-07-15", None, "point"),
    ("the cup final", "2026-07-19", None, "point"),
    ("the winger loaned out", "2026-08-02", None, "point"),
    ("the home opener, 2-1", "2026-08-15", None, "point"),
    ("the new striker signed", "2026-08-23", None, "point"),
    ("the bearing-as-primitive spec conversation", "2026-08-24", None, "point"),
    ("Riverside FC vs Lakeside FC (home)", "2026-08-29T19:30:00", None, "point"),
    ("Jordan's recital", "2026-09-04", None, "point"),
    ("Jordan's break", "2026-09-07", "2026-09-11", "state"),
    ("Jordan's follow-up", "2026-09-17T11:00:00", None, "point"),
    ("league Decision Day", "2026-11-07", None, "point"),
    ("the league playoff run", "2026-11-18", "2026-12-18", "state"),
    ("League Cup 2026", "2026-12-18", None, "point"),
]


@pytest.fixture
def db(fresh_db):
    """A temp database carrying the full schema plus the sample calendar."""
    fresh_db.execute_many(
        "INSERT INTO calendar_anchors "
        "(label, start_date, end_date, kind, certainty, created_at, created_by) "
        "VALUES (?, ?, ?, ?, 'fixed', datetime('now'), 'system')",
        SAMPLE_ANCHORS,
    )
    return fresh_db


# ---------------------------------------------------------------------------
# Stage 1 — the stored set
# ---------------------------------------------------------------------------

def test_stored_anchors_land_and_render(db):
    from core.anchors import list_stored

    stored = list_stored()
    labels = {s.anchor.label for s in stored}

    assert "the first conversation" in labels
    assert "Jordan's recital" in labels
    assert len(stored) == 15

    by_label = {s.anchor.label: s.anchor for s in stored}
    assert render_anchor(NOW, by_label["the first conversation"]) == (
        "214 days since the first conversation began"
    )
    assert render_anchor(NOW, by_label["conference trip"]) == (
        "131 days since conference trip ended"
    )
    assert render_anchor(NOW, by_label["Jordan's recital"]) == (
        "10 days until Jordan's recital"
    )


def test_playoffs_and_cup_nest_without_interfering(db):
    """league Cup sits on the playoff run's closing day. Two anchors, two lines,
    neither derived from the other — the star does not care that they nest."""
    from core.anchors import list_stored

    by_label = {s.anchor.label: s.anchor for s in list_stored()}
    assert render_anchor(NOW, by_label["the league playoff run"]) == (
        "85 days until the league playoff run begins"
    )
    assert render_anchor(NOW, by_label["League Cup 2026"]) == "115 days until League Cup 2026"


# ---------------------------------------------------------------------------
# Stage 1 — writes
# ---------------------------------------------------------------------------

def test_add_and_render_round_trip(db):
    from core.anchors import add, list_stored

    anchor_id, error = add("the Lakeside away leg", "2026-10-03", kind=KIND_POINT)
    assert error is None and anchor_id

    stored = {s.anchor_id: s.anchor for s in list_stored()}
    assert render_anchor(NOW, stored[anchor_id]) == (
        "39 days until the Lakeside away leg"
    )


def test_state_label_ending_in_a_boundary_verb_is_refused(db):
    """"league Playoffs begin" as a state renders "...begin begins". The guideline
    is enforced on write rather than left to the tool description."""
    from core.anchors import add

    anchor_id, error = add("league Playoffs begin", "2026-11-18", kind=KIND_STATE)
    assert anchor_id is None
    assert "begins" in error and "playoff run" in error

    # The same label is fine as a point — no verb is appended.
    anchor_id, error = add("league Playoffs begin", "2026-11-18", kind=KIND_POINT)
    assert error is None and anchor_id


@pytest.mark.parametrize(
    "kwargs,fragment",
    [
        (dict(label="", start="2026-09-01"), "needs a label"),
        (dict(label="x" * 200, start="2026-09-01"), "one line"),
        (dict(label="ok", start="not-a-date"), "Could not read start date"),
        (dict(label="ok", start="2026-09-01", kind="fortnight"), "kind must be"),
        (dict(label="ok", start="2026-09-01", certainty="maybe"), "certainty must be"),
        (dict(label="ok", start="2026-09-01", kind=KIND_POINT, end="2026-09-05"),
         "point event has no end date"),
        (dict(label="ok", start="2026-09-10", kind=KIND_STATE, end="2026-09-01"),
         "end date is before"),
    ],
)
def test_validation_refusals(db, kwargs, fragment):
    from core.anchors import add

    anchor_id, error = add(**kwargs)
    assert anchor_id is None
    assert fragment in error


def test_a_state_closes_by_update_not_removal(db):
    """The instinct is to delete a finished thing. A closed state is one of the
    most orienting lines there is, so closing must be an update."""
    from core.anchors import add, list_stored, update

    anchor_id, error = add("the self-authoring pause", "2026-08-05", kind=KIND_STATE)
    assert error is None

    stored = {s.anchor_id: s.anchor for s in list_stored()}
    assert render_anchor(NOW, stored[anchor_id]) == (
        "20 days since the self-authoring pause began"
    )

    assert update(anchor_id, end="2026-08-20") is None

    stored = {s.anchor_id: s.anchor for s in list_stored()}
    assert render_anchor(NOW, stored[anchor_id]) == (
        "5 days since the self-authoring pause ended"
    )


def test_giving_a_point_an_end_date_promotes_it_to_a_state(db):
    from core.anchors import add, list_stored, update

    anchor_id, _ = add("the sprint", "2026-08-20", kind=KIND_POINT)
    assert update(anchor_id, end="2026-09-03") is None

    stored = {s.anchor_id: s.anchor for s in list_stored()}
    assert stored[anchor_id].kind == KIND_STATE
    assert render_anchor(NOW, stored[anchor_id]) == "5 days since the sprint began"


def test_update_and_remove_reject_unknown_ids(db):
    from core.anchors import remove, update

    assert "No anchor with id 9999" in update(9999, label="x")
    assert "No anchor with id 9999" in remove(9999)


def test_remove_deletes(db):
    from core.anchors import add, list_stored, remove

    anchor_id, _ = add("a passing thing", "2026-09-01", kind=KIND_POINT)
    assert remove(anchor_id) is None
    assert anchor_id not in {s.anchor_id for s in list_stored()}


# ---------------------------------------------------------------------------
# Stage 2 — the computed general set and its window
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "label,expected",
    [
        ("Martin Luther King Jr. Day", "2026-01-19"),
        ("Memorial Day", "2026-05-25"),
        ("Labor Day", "2026-09-07"),
        ("Thanksgiving", "2026-11-26"),
        ("Indigenous Peoples' Day", "2026-10-12"),
    ],
)
def test_floating_holidays_land_on_the_right_weekday(label, expected):
    from core.anchors import builtin_anchors

    found = {a.label: a.start for a in builtin_anchors(2026)}
    assert found[label].date().isoformat() == expected


def test_general_anchors_are_windowed():
    """~40 a year and nobody chose any of them, so only the near ones render."""
    from core.anchors import general_anchors

    labels = {a.label for a in general_anchors(NOW)}
    assert "Labor Day" in labels          # 13 days out
    assert "autumn" in labels             # 28 days out
    assert "Christmas" not in labels      # 122 days out
    assert "Independence Day" not in labels  # 52 days back


def test_general_window_spans_the_year_boundary():
    """On Dec 28 the forward window reaches next year's New Year's Day, and the
    backward window still holds this year's Christmas."""
    from core.anchors import general_anchors

    labels = {a.label for a in general_anchors(datetime(2026, 12, 28, 9, 0))}
    assert {"Christmas", "New Year's Eve", "New Year's Day",
            "Martin Luther King Jr. Day"} <= labels


def test_shared_season_boundary_is_not_printed_twice():
    """Autumn begins exactly when summer ends. Admitting both edges would say
    the same instant twice, so a general state renders from its start only."""
    from core.anchors import general_anchors

    lines = [render_anchor(NOW, a) for a in general_anchors(NOW)]
    assert "28 days until autumn begins" in lines
    assert not any("summer ends" in line for line in lines)


def test_a_season_you_are_inside_describes_now():
    from core.anchors import general_anchors

    inside = datetime(2026, 9, 25, 9, 0)
    lines = [render_anchor(inside, a) for a in general_anchors(inside)]
    assert "3 days since autumn began" in lines


def test_personal_anchors_are_never_windowed(db):
    """The first conversation is 214 days back — outside any window we would
    plausibly pick, and exactly the line that must never scroll off."""
    from core.anchors import personal_anchors

    labels = {a.label for a in personal_anchors()}
    assert "the first conversation" in labels
    assert "League Cup 2026" in labels  # 115 days out


# ---------------------------------------------------------------------------
# Stage 5 — the block
# ---------------------------------------------------------------------------

def test_block_has_two_lists_and_lands_in_the_semistable_tier(db, monkeypatch):
    from prompt_builder.sources.bearings import BearingsSource

    monkeypatch.setattr(
        "prompt_builder.sources.bearings.datetime",
        type("D", (), {"now": staticmethod(lambda: NOW)}),
    )
    block = BearingsSource().get_context("", {})

    assert block is not None
    # Day-granular offsets edited in the moment via manage_anchors: system
    # placement in the semi-stable tier (after pulse_schedule, before the
    # second cache breakpoint), like the other self-edited state.
    assert block.placement == "system"
    assert 25 < block.priority <= 28
    assert "Personal:" in block.content and "General:" in block.content
    assert "214 days since the first conversation began" in block.content
    assert "13 days until Labor Day" in block.content


def test_block_is_sorted_chronologically_within_each_list(db, monkeypatch):
    """Not by |offset|. Nearest-first would interleave since/until lines and
    flip the reader's orientation on every row."""
    from prompt_builder.sources.bearings import BearingsSource

    monkeypatch.setattr(
        "prompt_builder.sources.bearings.datetime",
        type("D", (), {"now": staticmethod(lambda: NOW)}),
    )
    content = BearingsSource().get_context("", {}).content

    personal = content.split("Personal:")[1].split("General:")[0]
    rows = [ln.strip() for ln in personal.strip().splitlines() if ln.strip()]

    since = [i for i, r in enumerate(rows) if " since " in r]
    until = [i for i, r in enumerate(rows) if " until " in r]
    assert max(since) < min(until), "all 'since' lines precede all 'until' lines"

    counts = [int(r.split()[0].lstrip("~")) for r in rows]
    assert counts[:len(since)] == sorted(counts[:len(since)], reverse=True)
    assert counts[len(since):] == sorted(counts[len(since):])


def test_block_is_silent_when_there_is_nothing_to_say(db, monkeypatch):
    """P6 — the block never claims a horizon it merely failed to find one for.

    Reaching this branch needs the general set stubbed out: with a +45/-10 day
    window there is no date in the calendar year where nothing is in range, so
    in production the General list is never actually empty.
    """
    from core.anchors import list_stored, remove
    from prompt_builder.sources.bearings import BearingsSource

    for stored in list_stored():
        remove(stored.anchor_id)
    monkeypatch.setattr("core.anchors.general_anchors", lambda now: [])

    assert BearingsSource().get_context("", {}) is None


def test_block_disabled_by_config(db, monkeypatch):
    from prompt_builder.sources.bearings import BearingsSource

    monkeypatch.setattr(config, "TEMPORAL_BEARINGS_ENABLED", False, raising=False)
    assert BearingsSource().get_context("", {}) is None


# ---------------------------------------------------------------------------
# The tool handler
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _pin_handler_clock(monkeypatch):
    """Pin the anchor handler's clock to NOW.

    The handler renders bearings from its own `datetime.now()`
    (`agency/commands/handlers/anchor_handler.py:32`), so any test asserting a
    rendered bearing through it is only correct on the day it was written —
    "214 days since the first conversation began" had already drifted to 223.
    Two ways that bites: a hardcoded day count goes stale immediately, and an
    assertion on the VERB goes stale the day its date passes ("days until the
    Lakeside away leg" flips to "days since" after 2026-10-03).

    Autouse so the whole tool section is deterministic by construction rather
    than by each test remembering — the property the section already claims
    for itself. Same idiom as the block tests above, which pin the bearings
    source's datetime the same way.

    Do NOT fix a drifted assertion here by updating its number. That buys one
    more day and re-arms the same failure.
    """
    monkeypatch.setattr(
        "agency.commands.handlers.anchor_handler.datetime",
        type("D", (), {"now": staticmethod(lambda: NOW)}),
    )


def _call(op, **kw):
    from agency.commands.handlers.anchor_handler import exec_manage_anchors
    return exec_manage_anchors({"operation": op, **kw}, "tu_1", {"username": "ai"})


def test_tool_list_renders_bearings_with_ids(db):
    """`list` returns bearings, never raw dates — so the tool result and the
    block agree by construction rather than by discipline."""
    result = _call("list")

    assert not result.is_error
    assert "A-1: 214 days since the first conversation began" in result.content
    assert "2026-01-23" not in result.content


def test_tool_add_confirms_with_the_rendered_bearing(db):
    result = _call("add", label="the Lakeside away leg",
                   date="2026-10-03", kind="point")

    assert not result.is_error
    assert "days until the Lakeside away leg" in result.content


def test_tool_add_surfaces_the_verb_collision_as_a_usable_error(db):
    result = _call("add", label="league Playoffs begin",
                   date="2026-11-18", kind="state")

    assert result.is_error
    assert "playoff run" in result.content


def test_tool_update_closes_a_state(db):
    add_result = _call("add", label="the self-authoring pause",
                       date="2026-08-05", kind="state")
    anchor_id = int(add_result.content.split("A-")[1].split()[0])

    result = _call("update", anchor_id=anchor_id, end_date="2026-08-20")

    assert not result.is_error
    assert "the self-authoring pause ended" in result.content


def test_tool_remove(db):
    add_result = _call("add", label="a passing thing", date="2026-09-01", kind="point")
    anchor_id = int(add_result.content.split("A-")[1].split()[0])

    assert not _call("remove", anchor_id=anchor_id).is_error
    assert f"A-{anchor_id}:" not in _call("list").content


@pytest.mark.parametrize(
    "op,kw,fragment",
    [
        ("add", {}, "requires 'label', 'date', and 'kind'"),
        ("update", {}, "requires 'anchor_id'"),
        ("update", {"anchor_id": 1}, "at least one field"),
        ("remove", {}, "requires 'anchor_id'"),
        ("frobnicate", {}, "Unknown operation"),
    ],
)
def test_tool_argument_errors(db, op, kw, fragment):
    result = _call(op, **kw)
    assert result.is_error
    assert fragment in result.content
