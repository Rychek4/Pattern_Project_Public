"""
Temporal Bearings v1 — stage 3 (algorithm) and stage 4 (expression policy).

Covers:
- calendar-day vs float-day: the one real decision, pinned at the boundary
- purity: `now` is always a parameter; the clock is never read
- direction, and the today case where there is no direction
- point / open state / closed state, and nearest-boundary selection
- soft-date hedging on the number rather than the label
- the naive-local precondition, which fails loudly rather than silently
"""

from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

from core.bearings import (  # noqa: E402
    Anchor,
    BOUNDARY_END,
    BOUNDARY_NONE,
    BOUNDARY_START,
    CERTAINTY_SOFT,
    KIND_POINT,
    KIND_STATE,
    compute_offset,
    render_anchor,
    render_offset,
    select_boundary,
)

NOW = datetime(2026, 8, 24, 9, 14, 0)  # a Monday morning


# ---------------------------------------------------------------------------
# Stage 3 — the subtraction
# ---------------------------------------------------------------------------

def test_calendar_days_not_float_days():
    """The spec's worked example, and the reason cal_days exists.

    Aug 20 18:30 -> Aug 24 09:14 is 3.61 float days. A person says "4 days
    ago". Using floor(delta.days) here would reproduce exactly the
    off-by-one-day error the duration benchmarks measure.
    """
    offset = compute_offset(NOW, datetime(2026, 8, 20, 18, 30))

    assert offset.delta.days == -4          # timedelta floors toward -inf
    assert offset.delta.total_seconds() / 86400 == pytest.approx(-3.61, abs=0.01)
    assert offset.cal_days == -4
    assert render_offset(offset, "conference return") == "4 days since conference return"


def test_one_minute_across_midnight_is_one_calendar_day():
    """Two minutes apart, but a person calls it tomorrow — and so do we."""
    now = datetime(2026, 8, 24, 23, 59)
    offset = compute_offset(now, datetime(2026, 8, 25, 0, 1))

    assert offset.delta == timedelta(minutes=2)
    assert offset.cal_days == 1
    assert render_offset(offset, "the deadline") == "1 day until the deadline"


def test_twenty_three_hours_within_one_calendar_day_is_today():
    """Nearly a full day of clock time, still the same date. Still today."""
    now = datetime(2026, 8, 24, 0, 30)
    offset = compute_offset(now, datetime(2026, 8, 24, 23, 30))

    assert offset.cal_days == 0
    assert offset.is_today


@pytest.mark.parametrize(
    "target,expected_days",
    [
        (datetime(2026, 8, 24, 9, 14), 0),      # now itself
        (datetime(2026, 8, 25, 0, 0), 1),
        (datetime(2026, 9, 4, 0, 0), 11),
        (datetime(2026, 8, 5, 0, 0), -19),
        (datetime(2027, 2, 24, 0, 0), 184),     # across a year boundary
    ],
)
def test_signed_calendar_days(target, expected_days):
    assert compute_offset(NOW, target).cal_days == expected_days


def test_direction_predicates_are_mutually_exclusive():
    for target in (
        datetime(2026, 8, 20),
        datetime(2026, 8, 24, 23, 0),
        datetime(2026, 9, 4),
    ):
        offset = compute_offset(NOW, target)
        assert [offset.is_past, offset.is_today, offset.is_future].count(True) == 1


def test_offset_is_pure_and_never_reads_the_clock():
    """Same inputs, same output — the property every test here depends on."""
    target = datetime(2026, 9, 4, 8, 0)
    assert compute_offset(NOW, target) == compute_offset(NOW, target)


def test_aware_datetimes_are_rejected_loudly():
    """A silent UTC/local mix is wrong by up to a full calendar day.

    Subtracting .date() from a mixed pair does not raise on its own, so the
    guard is the only thing standing between an aware timestamp and a
    plausible-looking wrong answer.
    """
    aware = datetime(2026, 8, 20, 18, 30, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="naive local"):
        compute_offset(NOW, aware)
    with pytest.raises(ValueError, match="naive local"):
        compute_offset(aware, datetime(2026, 8, 20, 18, 30))


# ---------------------------------------------------------------------------
# Stage 4 — how it is said
# ---------------------------------------------------------------------------

def test_point_events_take_no_verb():
    """The absence of a verb asserts the event has no duration."""
    past = compute_offset(NOW, datetime(2026, 8, 20))
    future = compute_offset(NOW, datetime(2026, 9, 4))

    assert render_offset(past, "conference return") == "4 days since conference return"
    assert render_offset(future, "Jordan's recital") == "11 days until Jordan's recital"


@pytest.mark.parametrize(
    "target,boundary,expected",
    [
        (datetime(2026, 8, 5), BOUNDARY_START, "19 days since self-authoring pause began"),
        (datetime(2026, 7, 21), BOUNDARY_END, "34 days since conference trip ended"),
        (datetime(2026, 9, 13), BOUNDARY_START, "20 days until Harvest Festival begins"),
        (datetime(2026, 9, 16), BOUNDARY_END, "23 days until Harvest Festival ends"),
    ],
)
def test_state_boundary_verbs(target, boundary, expected):
    label = expected.split(" ", 3)[3].rsplit(" ", 1)[0]
    assert render_offset(compute_offset(NOW, target), label, boundary=boundary) == expected


def test_exact_day_counts_are_not_bucketed():
    """No "about three weeks". The precision is free; throwing it away is not."""
    assert render_offset(
        compute_offset(NOW, datetime(2026, 12, 25)), "Christmas"
    ) == "123 days until Christmas"


def test_singular_day():
    assert render_offset(
        compute_offset(NOW, datetime(2026, 8, 23)), "the launch"
    ) == "1 day since the launch"


def test_today_has_no_direction():
    """On the day itself the signed difference is zero — there is nothing
    to state a direction about, and no count worth printing."""
    later_today = compute_offset(NOW, datetime(2026, 8, 24, 17, 0))
    earlier_today = compute_offset(NOW, datetime(2026, 8, 24, 6, 0))

    assert render_offset(later_today, "Jordan's recital") == "today — Jordan's recital"
    assert render_offset(earlier_today, "the call") == "today — the call"


def test_today_keeps_the_state_verb():
    offset = compute_offset(NOW, datetime(2026, 8, 24, 6, 0))
    assert render_offset(
        offset, "the fast", boundary=BOUNDARY_START
    ) == "today — the fast began"


def test_soft_certainty_hedges_the_number_not_the_label():
    """The uncertainty is in the date, therefore in the count — so the count
    carries it, rather than a parenthetical arguing with the preposition."""
    offset = compute_offset(NOW, datetime(2026, 9, 11))

    assert render_offset(offset, "Riverside match") == "18 days until Riverside match"
    assert render_offset(
        offset, "Riverside match", certainty=CERTAINTY_SOFT
    ) == "~18 days until Riverside match"


def test_soft_certainty_is_suppressed_on_today():
    offset = compute_offset(NOW, datetime(2026, 8, 24, 17, 0))
    assert render_offset(
        offset, "Riverside match", certainty=CERTAINTY_SOFT
    ) == "today — Riverside match"


def test_every_line_references_now_and_nothing_else():
    """P1, mechanically: one anchor in, one bearing out. A rendered line
    carrying a number derived from two anchors would be a bug."""
    anchors = [
        Anchor("conference return", datetime(2026, 8, 20)),
        Anchor("Jordan's recital", datetime(2026, 9, 4)),
        Anchor("Riverside match", datetime(2026, 9, 11)),
    ]
    lines = [render_anchor(NOW, a) for a in anchors]

    # Removing any anchor leaves the others' bearings untouched.
    for i in range(len(anchors)):
        subset = anchors[:i] + anchors[i + 1:]
        assert [render_anchor(NOW, a) for a in subset] == lines[:i] + lines[i + 1:]


# ---------------------------------------------------------------------------
# Boundary selection — always the edge nearest now
# ---------------------------------------------------------------------------

def test_point_anchor_has_no_boundary():
    anchor = Anchor("conference return", datetime(2026, 8, 20), kind=KIND_POINT)
    offset, boundary = select_boundary(NOW, anchor)

    assert boundary == BOUNDARY_NONE
    assert offset.cal_days == -4


def test_open_state_reports_its_only_edge():
    anchor = Anchor(
        "self-authoring pause", datetime(2026, 8, 5), kind=KIND_STATE, end=None
    )
    assert render_anchor(NOW, anchor) == "19 days since self-authoring pause began"


def test_closed_past_state_reports_its_end():
    """Both edges are behind; the end is nearer."""
    anchor = Anchor(
        "conference trip",
        datetime(2026, 7, 10),
        kind=KIND_STATE,
        end=datetime(2026, 7, 21),
    )
    assert render_anchor(NOW, anchor) == "34 days since conference trip ended"


def test_state_you_are_inside_reports_its_start():
    """Started 4 days ago, ends in 10 — the start is nearer, and "since it
    began" is what a person inside a span actually says."""
    anchor = Anchor(
        "the sprint",
        datetime(2026, 8, 20),
        kind=KIND_STATE,
        end=datetime(2026, 9, 3),
    )
    assert render_anchor(NOW, anchor) == "4 days since the sprint began"


def test_future_state_reports_its_start():
    anchor = Anchor(
        "Harvest Festival",
        datetime(2026, 9, 13),
        kind=KIND_STATE,
        end=datetime(2026, 9, 16),
    )
    assert render_anchor(NOW, anchor) == "20 days until Harvest Festival begins"


def test_ties_favour_the_start():
    """Equidistant edges: prefer the start, so a span is never described by
    its end while its beginning is equally close."""
    anchor = Anchor(
        "the retreat",
        datetime(2026, 8, 21),
        kind=KIND_STATE,
        end=datetime(2026, 8, 27),
    )
    _, boundary = select_boundary(NOW, anchor)
    assert boundary == BOUNDARY_START


def test_soft_certainty_flows_through_render_anchor():
    anchor = Anchor(
        "Riverside match", datetime(2026, 9, 11), certainty=CERTAINTY_SOFT
    )
    assert render_anchor(NOW, anchor) == "~18 days until Riverside match"


# ---------------------------------------------------------------------------
# Count vs tense — cal_days governs one, the clock governs the other
# ---------------------------------------------------------------------------

def test_tense_follows_the_clock_while_count_follows_the_calendar():
    """A state that began at 6am today "began"; one starting at 5pm "begins".

    Both are is_today, so calendar-day direction cannot decide tense. Keying
    the verb on cal_days renders "the fast begins" for a fast already six
    hours old.
    """
    already = compute_offset(NOW, datetime(2026, 8, 24, 6, 0))
    not_yet = compute_offset(NOW, datetime(2026, 8, 24, 17, 0))

    assert already.is_today and not_yet.is_today
    assert already.has_occurred and not not_yet.has_occurred
    assert render_offset(already, "the fast", boundary=BOUNDARY_START) == (
        "today — the fast began"
    )
    assert render_offset(not_yet, "the fast", boundary=BOUNDARY_START) == (
        "today — the fast begins"
    )


def test_count_still_ignores_the_clock_across_midnight():
    """Two minutes of clock time, one calendar day, and a future tense."""
    now = datetime(2026, 8, 24, 23, 59)
    offset = compute_offset(now, datetime(2026, 8, 25, 0, 1))

    assert not offset.has_occurred
    assert render_offset(offset, "the fast", boundary=BOUNDARY_START) == (
        "1 day until the fast begins"
    )


# ---------------------------------------------------------------------------
# Golden test — the fuzzy path, byte-identical through the new pipeline
# ---------------------------------------------------------------------------

def _legacy_fuzzy(now: datetime, dt: datetime) -> str:
    """The original format_fuzzy_relative_time body, verbatim except that
    now() is a parameter. This is the oracle: render_fuzzy(compute_offset(...))
    must agree with it everywhere, or the refactor changed behaviour."""
    diff = now - dt
    seconds = diff.total_seconds()
    if seconds < 0:
        return "Just now"
    if seconds < 30:
        return "Just now"
    elif seconds < 120:
        return "A moment ago"
    elif seconds < 600:
        return "A few minutes ago"
    elif seconds < 1200:
        return "Several minutes ago"
    elif seconds < 2700:
        return "Around half an hour ago"
    elif seconds < 5400:
        return "About an hour ago"
    elif seconds < 10800:
        return "A couple hours ago"
    if dt.date() == now.date():
        return "Earlier today"
    yesterday = now.date().toordinal() - 1
    if dt.date().toordinal() == yesterday:
        return "Yesterday"
    days = diff.days
    if days < 7:
        return "A few days ago"
    elif days < 14:
        return "Last week"
    elif days < 30:
        return "A couple weeks ago"
    elif days < 60:
        return "Last month"
    else:
        return "A while ago"


# Three reference nows: just after midnight, midday, and just before midnight
# — the same-day and yesterday branches depend on where in the day now falls.
_GOLDEN_NOWS = [
    datetime(2026, 8, 24, 0, 10, 0),
    datetime(2026, 8, 24, 12, 0, 0),
    datetime(2026, 8, 24, 23, 55, 0),
]


def _golden_deltas():
    """Every bucket boundary ±1s, a dense second-scale sweep, and an hourly
    sweep out to 90 days. ~450 cases per reference now."""
    from datetime import timedelta

    seconds = set()
    for edge in (0, 30, 120, 600, 1200, 2700, 5400, 10800):
        seconds.update((edge - 1, edge, edge + 1))
    seconds.update(range(-120, 0, 13))          # future times
    seconds.update(range(0, 11000, 97))         # dense same-scale sweep
    for s in sorted(seconds):
        yield timedelta(seconds=s)
    for h in range(3, 24 * 90, 7):              # hourly out to 90 days
        yield timedelta(hours=h, minutes=11)


def test_fuzzy_refactor_is_byte_identical():
    from core.bearings import compute_offset, render_fuzzy

    checked = 0
    for now in _GOLDEN_NOWS:
        for delta in _golden_deltas():
            dt = now - delta
            expected = _legacy_fuzzy(now, dt)
            actual = render_fuzzy(compute_offset(now, dt))
            assert actual == expected, (
                f"divergence at now={now}, dt={dt} (delta={delta}): "
                f"legacy={expected!r}, pipeline={actual!r}"
            )
            checked += 1
    assert checked > 1000


def test_fuzzy_wrapper_keeps_the_public_contract():
    """The real format_fuzzy_relative_time, clock and all."""
    from datetime import timedelta

    from core.temporal import format_fuzzy_relative_time

    now = datetime.now()
    assert format_fuzzy_relative_time(now - timedelta(seconds=5)) == "Just now"
    assert format_fuzzy_relative_time(now - timedelta(minutes=5)) == "A few minutes ago"
    assert format_fuzzy_relative_time(now - timedelta(days=100)) == "A while ago"


# ---------------------------------------------------------------------------
# render_stamp — exact inline stamps for never-persisted tool results
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "target,expected",
    [
        (datetime(2026, 8, 24, 6, 0), "today"),
        (datetime(2026, 8, 23, 22, 0), "yesterday"),
        (datetime(2026, 8, 25, 8, 0), "tomorrow"),
        (datetime(2026, 8, 20, 18, 30), "4 days ago"),   # 3.61 float days
        (datetime(2026, 9, 4, 0, 0), "in 11 days"),
        (datetime(2026, 2, 1, 0, 0), "204 days ago"),
    ],
)
def test_render_stamp(target, expected):
    from core.bearings import render_stamp

    assert render_stamp(compute_offset(NOW, target)) == expected


def test_render_stamp_uses_calendar_days_not_float_days():
    """Same off-by-one pin as the block: two minutes across midnight is
    'yesterday', twenty-three hours within the same date is 'today'."""
    from core.bearings import render_stamp

    late = datetime(2026, 8, 24, 0, 1)
    assert render_stamp(compute_offset(late, datetime(2026, 8, 23, 23, 59))) == "yesterday"
    assert render_stamp(compute_offset(datetime(2026, 8, 24, 0, 30),
                                       datetime(2026, 8, 24, 23, 30))) == "today"


def test_format_day_stamp_public_contract():
    from datetime import timedelta

    from core.temporal import format_day_stamp

    now = datetime.now()
    assert format_day_stamp(now - timedelta(minutes=1)) == "today"
    assert format_day_stamp(now - timedelta(days=100)) == "100 days ago"
