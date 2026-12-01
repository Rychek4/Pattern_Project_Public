"""
Pattern Project - Temporal Bearings

Renders a dated thing as an offset from now: "4 days since the conference",
"11 days until the dentist appointment". Every line references now and only now.

This module is stages 3 and 4 of the bearing pipeline:

    1. input path    (store)        - where anchors come from
    2. policy        (store)        - what gets in
    3. ALGORITHM     (here)         - the subtraction. Lossless.
    4. POLICY        (here)         - how it is said. All lossiness.
    5. output path   (block/sites)  - where the string lands

The stages either side of these two are deliberately absent. This module
does not know what an anchor is, whether one should be shown, how a list
of them is ordered, or what time it is. `now` is always a parameter.

Precondition: every datetime is NAIVE LOCAL, the project-wide convention
(see core.temporal.utc_to_local). Conversion happens at the read boundary,
in stage 1, before anything reaches this module.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

# Anchor kinds
KIND_POINT = "point"    # an event with no duration worth modeling
KIND_STATE = "state"    # something that began, and may or may not have ended

# Date certainty
CERTAINTY_FIXED = "fixed"
CERTAINTY_SOFT = "soft"

# Which boundary of an anchor an offset targets
BOUNDARY_NONE = "none"      # a point event
BOUNDARY_START = "start"
BOUNDARY_END = "end"

# Stage 4 vocabulary. `since`/`until` rather than `behind`/`ahead`: both of
# the latter collide with schedule idioms that invert them ("running behind",
# "ahead of schedule"), and the underlying spatial metaphor is genuinely
# ambiguous - English speakers split ~50/50 on whether a meeting "moved
# forward two days" lands earlier or later. `since`/`until` carry direction
# lexically, take a duration natively, and align at equal width.
_DIRECTION_PAST = "since"
_DIRECTION_FUTURE = "until"

# Boundary verb by (boundary, has_occurred). A point event takes no verb at all,
# and that absence is load-bearing: it asserts the event has no duration.
# One state rendered bare breaks the distinction everywhere in the block,
# so this table is the only place the choice is made.
_BOUNDARY_VERB = {
    (BOUNDARY_START, True): "began",
    (BOUNDARY_START, False): "begins",
    (BOUNDARY_END, True): "ended",
    (BOUNDARY_END, False): "ends",
}


@dataclass(frozen=True)
class Offset:
    """The lossless result of one subtraction.

    Carries no vocabulary. Stage 4 owns every word; this object owns every
    number, and nothing upstream of stage 4 is permitted to round.

    Attributes:
        delta: target - now, exact. Canonical, never rounded here. Kept for
            scales finer than days, which are not rendered.
        cal_days: Signed CALENDAR-day difference (negative = past, 0 = today).
            This is the quantity day-scale phrasing uses - not
            floor(delta.days). Aug 20 18:30 -> Aug 24 09:14 is 3.61 float
            days but 4 calendar days, and a person says "4 days ago".
            Getting this wrong reproduces exactly the off-by-one error that
            duration benchmarks measure on frontier models.
    """

    delta: timedelta
    cal_days: int

    @property
    def is_today(self) -> bool:
        """True when the target falls on today's calendar date."""
        return self.cal_days == 0

    @property
    def is_past(self) -> bool:
        """True when the target falls on an earlier calendar date."""
        return self.cal_days < 0

    @property
    def is_future(self) -> bool:
        """True when the target falls on a later calendar date."""
        return self.cal_days > 0

    @property
    def has_occurred(self) -> bool:
        """True when the target moment is actually behind us on the clock.

        Distinct from is_past, and the distinction is load-bearing: the
        COUNT comes from cal_days (calendar-day semantics - "4 days since"),
        but the TENSE comes from delta (did this happen yet). A state that
        began at 6am today is is_today, not is_past, yet it plainly
        "began" rather than "begins".
        """
        return self.delta.total_seconds() < 0


@dataclass(frozen=True)
class Anchor:
    """A dated thing worth orienting by.

    The shape only. Where anchors are stored, which ones are admitted, and
    how they are ordered are all stage 1, 2 and 5 concerns that live
    elsewhere; this type exists here so the store and the renderer cannot
    drift into two parallel definitions of the same thing.

    Attributes:
        label: What the anchor is, in the words a person would use.
        start: When it happened, or began.
        kind: KIND_POINT or KIND_STATE.
        end: For a state that has closed, when it ended. None means the
            state is still open (or the anchor is a point).
        certainty: CERTAINTY_FIXED or CERTAINTY_SOFT. Describes confidence
            in the DATE, not in whether the event occurs.
    """

    label: str
    start: datetime
    kind: str = KIND_POINT
    end: Optional[datetime] = None
    certainty: str = CERTAINTY_FIXED


def _require_naive(name: str, value: datetime) -> None:
    """Reject aware datetimes at the door.

    Mixing an aware UTC datetime with naive local time does not raise on
    `.date()` subtraction - it silently returns an answer that is wrong by
    up to a full calendar day, which is precisely the error this module
    exists to eliminate. Conversion belongs at the read boundary
    (core.temporal.utc_to_local), so reaching here aware is a bug upstream.
    """
    if value.tzinfo is not None:
        raise ValueError(
            f"{name} must be naive local (project convention); got an "
            f"aware datetime. Convert at the read boundary with "
            f"core.temporal.utc_to_local before computing a bearing."
        )


def compute_offset(now: datetime, target: datetime) -> Offset:
    """Stage 3: the subtraction. One operation, no vocabulary, no rounding.

    Args:
        now: The reference moment. Always passed in, never read from the
            clock, so every bearing in a build shares one origin and every
            test can freeze it.
        target: The moment being measured.

    Returns:
        An Offset carrying the exact delta and the signed calendar-day
        difference.

    Raises:
        ValueError: If either datetime is timezone-aware.
    """
    _require_naive("now", now)
    _require_naive("target", target)

    return Offset(
        delta=target - now,
        cal_days=(target.date() - now.date()).days,
    )


def render_offset(
    offset: Offset,
    label: str,
    *,
    boundary: str = BOUNDARY_NONE,
    certainty: str = CERTAINTY_FIXED,
) -> str:
    """Stage 4: say it. All lossiness lives here.

    Renders exactly one anchor, referenced to now and to nothing else. A
    rendered line containing a number derived from two anchors is a bug -
    single-fact star-shaped orientation measures far more reliably than
    pairwise, and the whole convention depends on it.

    Day counts are exact. No bucketing, no "about three weeks": a frontier
    model reads "127 days until" as readily as an approximation, and the
    approximation throws away the precision for nothing.

    Args:
        offset: The Offset from compute_offset.
        label: What the anchor is.
        boundary: BOUNDARY_NONE for a point event, or BOUNDARY_START /
            BOUNDARY_END naming which edge of a state this offset targets.
        certainty: CERTAINTY_SOFT hedges the day count with "~". The
            uncertainty is in the date, therefore in the number - so the
            number is what carries the hedge, not a parenthetical suffix
            that has to argue with the preposition in front of it.

    Returns:
        One line, e.g. "4 days since the conference" or
        "19 days since kitchen renovation began".
    """
    verb = _BOUNDARY_VERB.get((boundary, offset.has_occurred), "")
    tail = f"{label} {verb}".rstrip() if verb else label

    # On the day itself the signed calendar difference is zero, so there is
    # no direction to state and no count worth printing. "today" is exact,
    # not an approximation - and a hedge on it would be meaningless, so the
    # tilde is suppressed here too.
    if offset.is_today:
        return f"today — {tail}"

    days = abs(offset.cal_days)
    unit = "day" if days == 1 else "days"
    hedge = "~" if certainty == CERTAINTY_SOFT else ""
    direction = _DIRECTION_PAST if offset.is_past else _DIRECTION_FUTURE

    return f"{hedge}{days} {unit} {direction} {tail}"


def render_fuzzy(offset: Offset) -> str:
    """Stage 4, legacy vocabulary: the pre-bearings fuzzy bucket strings.

    Byte-identical to what format_fuzzy_relative_time has always produced -
    "A few minutes ago", "Earlier today", "A while ago" - reproduced here so
    the fuzzy path flows through the same Offset as the bearings path. The
    wrapper in core.temporal keeps the old call sites' contract; a golden
    test in tests/test_bearings.py pins every bucket boundary against the
    original implementation.

    Kept alongside render_offset deliberately: these buckets are COARSE, and
    coarseness is what lets a rendering sit in the cached prompt prefix
    without re-billing it daily ("A few days ago" spans days 2-6). Exact
    bearings are for the live message and never-persisted tool results;
    fuzzy is for anything cached. Which call site gets which is a placement
    decision, not a phrasing preference.
    """
    seconds = -offset.delta.total_seconds()  # positive = past

    # The original returned "Just now" for future times (seconds < 0) and for
    # anything under 30s; one comparison covers both.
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

    if offset.is_today:
        return "Earlier today"
    if offset.cal_days == -1:
        return "Yesterday"

    # NOTE: floor of exact elapsed days, NOT cal_days - the original used
    # (now - dt).days and byte-identity wins over consistency here. The two
    # disagree only inside buckets this coarse, so no reader can tell.
    days = (-offset.delta).days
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


def render_stamp(offset: Offset) -> str:
    """Stage 4, inline vocabulary: an exact day-scale stamp for tool results.

    "today", "yesterday", "4 days ago", "in 11 days". Used where a timestamp
    rides parenthetically on content that is its own label - memory search
    results, file biographies, narrative windows. `ago`/`in` rather than the
    block's `since`/`until` because this is inline English, not a sorted
    column: the alignment argument for since/until only applies where the
    offset is a sort key, and "(4 days since)" dangles without an object.

    Exact counts, same as the block - the same Offset, the same cal_days,
    no bucketing. ONLY for never-persisted surfaces (tool results live for
    one turn and are not written to conversation history): an exact count
    changes daily, so a call site whose output lands in the cached prompt
    prefix must use render_fuzzy instead. Which function a site gets is a
    placement decision: most memories in a mature store are months old,
    so exact counts in the cached prefix would re-bill it daily.
    """
    if offset.cal_days == 0:
        return "today"
    if offset.cal_days == -1:
        return "yesterday"
    if offset.cal_days == 1:
        return "tomorrow"
    days = abs(offset.cal_days)
    return f"{days} days ago" if offset.cal_days < 0 else f"in {days} days"


def select_boundary(now: datetime, anchor: Anchor) -> tuple:
    """Pick the edge of an anchor that the bearing should target.

    Always the boundary NEAREST now. Rendering both edges of a span would
    make the line a two-anchor fact, which is the same constraint that
    rules out "day 4 of 11 between X and Y" - so nearest-only is not a
    simplification, it is the rule the whole convention rests on.

    Falls out uniformly: a closed past state reports how long since it
    ended, a span you are inside reports how long since it began, and a
    future span reports how long until it begins.

    Args:
        now: The reference moment.
        anchor: The anchor to measure.

    Returns:
        (Offset, boundary) where boundary is one of the BOUNDARY_* values.

    Raises:
        ValueError: If a datetime on the anchor is timezone-aware.
    """
    start_offset = compute_offset(now, anchor.start)

    if anchor.kind != KIND_STATE:
        return start_offset, BOUNDARY_NONE

    if anchor.end is None:
        # An open state has only one edge so far.
        return start_offset, BOUNDARY_START

    end_offset = compute_offset(now, anchor.end)
    if abs(end_offset.cal_days) < abs(start_offset.cal_days):
        return end_offset, BOUNDARY_END
    return start_offset, BOUNDARY_START


def render_anchor(now: datetime, anchor: Anchor) -> str:
    """Render one anchor as a bearing from now. Stages 3 and 4 composed.

    The convenience entry point for callers that hold whole anchors. Callers
    that already have an Offset - memory timestamps, which arrive as bare
    datetimes with the label carried by the memory itself - should use
    compute_offset and render_offset directly.

    Args:
        now: The reference moment.
        anchor: The anchor to render.

    Returns:
        One line, referenced to now.
    """
    offset, boundary = select_boundary(now, anchor)
    return render_offset(
        offset,
        anchor.label,
        boundary=boundary,
        certainty=anchor.certainty,
    )
