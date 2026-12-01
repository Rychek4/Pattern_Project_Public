"""
Pattern Project - Anchor Store

Stages 1 and 2 of the temporal bearing pipeline: where anchors come from, and
which of them are admitted. Stages 3 and 4 (the subtraction and the phrasing)
live in core/bearings.py and know nothing about any of this.

Two classes of anchor, and the difference is not cosmetic:

  PERSONAL  Stored in calendar_anchors. Entered by a user or by the AI. Each
            one exists because someone decided it was worth tracking, so the
            curation IS the filter and there is no window. A window would
            eventually push the oldest landmark outside it, and the oldest
            landmark is often precisely the line that should never scroll
            off.

  GENERAL   Computed, never stored: fixed and floating federal holidays, the
            solstices and equinoxes. ~40 a year, and nobody chose any of them,
            so they need a window. A general anchor's value decays with
            distance in a way a personal one's does not - a wedding five months
            out is worth carrying, Christmas five months out tells you nothing
            the date does not already tell you.

Computing the general set rather than seeding it means no migration, no annual
re-seed, and nothing that can go stale.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

from core.bearings import (
    Anchor,
    CERTAINTY_FIXED,
    CERTAINTY_SOFT,
    KIND_POINT,
    KIND_STATE,
)

# Anchor classes
CLASS_PERSONAL = "personal"
CLASS_GENERAL = "general"

# Admission window for GENERAL anchors only, in calendar days. Asymmetric
# because a passed holiday leaves ordinary awareness far faster than an
# approaching one enters it: Christmas is in the air ~6 weeks out, a season
# change ~2-3, and neither is worth a line a fortnight after it passed.
GENERAL_WINDOW_FORWARD = 45
GENERAL_WINDOW_BACK = 10

# Labels that would collide with a boundary verb: "Playoffs begin" as a
# state start renders "until Playoffs begin begins". Enforced on write
# rather than left to the tool description.
_BOUNDARY_WORDS = {"begin", "began", "begins", "start", "started", "starts",
                   "end", "ended", "ends", "finish", "finished", "finishes"}

MAX_LABEL_LENGTH = 80


@dataclass(frozen=True)
class StoredAnchor:
    """One row of calendar_anchors, with its id for editing."""

    anchor_id: int
    anchor: Anchor
    created_by: Optional[str] = None


def _parse(value: str) -> datetime:
    """Parse a stored date or datetime into naive local.

    Bare 'YYYY-MM-DD' becomes midnight. Values are written by the tool,
    never by CURRENT_TIMESTAMP, so they are already local wall clock and need
    no UTC conversion.
    """
    return datetime.fromisoformat(value)


# ---------------------------------------------------------------------------
# Personal anchors — the stored set
# ---------------------------------------------------------------------------

def list_stored(include_ids: bool = True) -> List[StoredAnchor]:
    """Every personal anchor. No window, no filtering, no ordering promise."""
    from core.database import get_database

    rows = get_database().execute(
        "SELECT id, label, start_date, end_date, kind, certainty, created_by "
        "FROM calendar_anchors ORDER BY start_date ASC, id ASC",
        fetch=True,
    ) or []

    out: List[StoredAnchor] = []
    for r in rows:
        try:
            out.append(StoredAnchor(
                anchor_id=r["id"],
                anchor=Anchor(
                    label=r["label"],
                    start=_parse(r["start_date"]),
                    kind=r["kind"] or KIND_POINT,
                    end=_parse(r["end_date"]) if r["end_date"] else None,
                    certainty=r["certainty"] or CERTAINTY_FIXED,
                ),
                created_by=r["created_by"],
            ))
        except (ValueError, TypeError, KeyError):
            # One malformed row must not blank the whole block.
            from core.logger import log_error
            log_error(f"calendar_anchors: skipping unparseable row {r['id']}")
    return out


def validate(label: str, start: str, end: Optional[str], kind: str,
             certainty: str) -> Optional[str]:
    """Check an anchor before it is written. Returns an error string, or None.

    Kept separate from the write so the tool handler can report a specific
    reason rather than a generic failure.
    """
    if not label or not label.strip():
        return "An anchor needs a label."
    if len(label) > MAX_LABEL_LENGTH:
        return (f"Label is {len(label)} characters; keep it under "
                f"{MAX_LABEL_LENGTH} so the bearing stays one line.")
    if kind not in (KIND_POINT, KIND_STATE):
        return f"kind must be '{KIND_POINT}' or '{KIND_STATE}'."
    if certainty not in (CERTAINTY_FIXED, CERTAINTY_SOFT):
        return f"certainty must be '{CERTAINTY_FIXED}' or '{CERTAINTY_SOFT}'."

    try:
        start_dt = _parse(start)
    except (ValueError, TypeError):
        return f"Could not read start date '{start}'. Use YYYY-MM-DD."

    if kind == KIND_POINT and end:
        return ("A point event has no end date. Use kind='state' for something "
                "with duration.")

    if end:
        try:
            end_dt = _parse(end)
        except (ValueError, TypeError):
            return f"Could not read end date '{end}'. Use YYYY-MM-DD."
        if end_dt < start_dt:
            return "The end date is before the start date."

    if kind == KIND_STATE:
        last = label.strip().rstrip(".").split()[-1].lower()
        if last in _BOUNDARY_WORDS:
            return (f"A state label must not end in '{last}' — the renderer "
                    f"adds the verb itself, so this would read "
                    f"'...{label} begins'. Name the thing, not the moment: "
                    f"'the playoff run', not 'Playoffs begin'.")

    return None


def add(label: str, start: str, kind: str = KIND_POINT,
        end: Optional[str] = None, certainty: str = CERTAINTY_FIXED,
        created_by: str = "ai") -> Tuple[Optional[int], Optional[str]]:
    """Write one anchor. Returns (anchor_id, error)."""
    error = validate(label, start, end, kind, certainty)
    if error:
        return None, error

    from core.database import get_database
    db = get_database()
    db.execute(
        "INSERT INTO calendar_anchors "
        "(label, start_date, end_date, kind, certainty, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (label.strip(), start, end, kind, certainty,
         datetime.now().isoformat(), created_by),
    )
    row = db.execute(
        "SELECT id FROM calendar_anchors ORDER BY id DESC LIMIT 1", fetch=True
    )
    return (row[0]["id"] if row else None), None


def update(anchor_id: int, **fields) -> Optional[str]:
    """Change an anchor in place. Returns an error string, or None.

    This is how a state closes: set end_date rather than removing the row. A
    closed state is one of the most orienting lines in the block
    ("131 days since the conference ended"); deleting it throws that away.
    """
    from core.database import get_database
    db = get_database()

    row = db.execute(
        "SELECT label, start_date, end_date, kind, certainty "
        "FROM calendar_anchors WHERE id = ?", (anchor_id,), fetch=True
    )
    if not row:
        return f"No anchor with id {anchor_id}."
    current = dict(row[0])

    merged = {
        "label": fields.get("label", current["label"]),
        "start": fields.get("start", current["start_date"]),
        "end": fields.get("end", current["end_date"]),
        "kind": fields.get("kind", current["kind"]),
        "certainty": fields.get("certainty", current["certainty"]),
    }
    # Promoting a point to a state by giving it an end date is the common case
    # and should not require naming kind explicitly.
    if merged["end"] and merged["kind"] == KIND_POINT and "kind" not in fields:
        merged["kind"] = KIND_STATE

    error = validate(**merged)
    if error:
        return error

    db.execute(
        "UPDATE calendar_anchors SET label = ?, start_date = ?, end_date = ?, "
        "kind = ?, certainty = ? WHERE id = ?",
        (merged["label"].strip(), merged["start"], merged["end"],
         merged["kind"], merged["certainty"], anchor_id),
    )
    return None


def remove(anchor_id: int) -> Optional[str]:
    """Delete an anchor. Returns an error string, or None."""
    from core.database import get_database
    db = get_database()
    row = db.execute(
        "SELECT id FROM calendar_anchors WHERE id = ?", (anchor_id,), fetch=True
    )
    if not row:
        return f"No anchor with id {anchor_id}."
    db.execute("DELETE FROM calendar_anchors WHERE id = ?", (anchor_id,))
    return None


# ---------------------------------------------------------------------------
# General anchors — the computed set
# ---------------------------------------------------------------------------

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth given weekday of a month (weekday: Mon=0). n=-1 for the last."""
    if n > 0:
        first = date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + timedelta(days=offset + 7 * (n - 1))
    last_day = (date(year, month + 1, 1) - timedelta(days=1)
                if month < 12 else date(year, 12, 31))
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


# Season starts, to the day. The astronomical instant drifts a few hours a
# year and nobody orients by the minute of an equinox.
_SEASONS = [(3, 20, "spring"), (6, 21, "summer"),
            (9, 22, "autumn"), (12, 21, "winter")]


def builtin_anchors(year: int) -> List[Anchor]:
    """The general anchor set for one year. Pure — no storage, no staleness.

    Holidays are points. Seasons are states running to the next season's
    start, so a season reads as "29 days until autumn begins" beforehand and
    "5 days since autumn began" once you are inside it.
    """
    def d(month: int, day: int) -> datetime:
        return datetime(year, month, day)

    anchors = [
        Anchor("New Year's Day", d(1, 1)),
        Anchor("Valentine's Day", d(2, 14)),
        Anchor("Tax Day", d(4, 15)),
        Anchor("Juneteenth", d(6, 19)),
        Anchor("Independence Day", d(7, 4)),
        Anchor("Halloween", d(10, 31)),
        Anchor("Veterans Day", d(11, 11)),
        Anchor("Christmas", d(12, 25)),
        Anchor("New Year's Eve", d(12, 31)),
    ]

    floating = [
        ("Martin Luther King Jr. Day", 1, 0, 3),
        ("Presidents' Day", 2, 0, 3),
        ("Memorial Day", 5, 0, -1),
        ("Labor Day", 9, 0, 1),
        ("Indigenous Peoples' Day", 10, 0, 2),
        ("Thanksgiving", 11, 3, 4),
    ]
    for label, month, weekday, n in floating:
        day = _nth_weekday(year, month, weekday, n)
        anchors.append(Anchor(label, datetime(day.year, day.month, day.day)))

    for i, (month, day, name) in enumerate(_SEASONS):
        nxt_month, nxt_day, _ = _SEASONS[(i + 1) % len(_SEASONS)]
        nxt_year = year if i < len(_SEASONS) - 1 else year + 1
        anchors.append(Anchor(
            name, d(month, day), kind=KIND_STATE,
            end=datetime(nxt_year, nxt_month, nxt_day),
        ))

    return anchors


def general_anchors(now: datetime) -> List[Anchor]:
    """General anchors inside the admission window, spanning the year boundary.

    Three years are generated because the window reaches across New Year in
    both directions: on Dec 20 the forward window includes next year's
    New Year's Day, and on Jan 5 the backward window still holds Christmas.
    """
    from core.bearings import BOUNDARY_END, select_boundary

    candidates: List[Anchor] = []
    for year in (now.year - 1, now.year, now.year + 1):
        candidates.extend(builtin_anchors(year))

    admitted = []
    for anchor in candidates:
        offset, boundary = select_boundary(now, anchor)
        if not (-GENERAL_WINDOW_BACK <= offset.cal_days <= GENERAL_WINDOW_FORWARD):
            continue
        # A general state renders from its START only. Consecutive seasons
        # share a boundary date - autumn begins exactly when summer ends - so
        # admitting both edges prints the same instant twice, once as
        # "28 days until autumn begins" and once as "28 days until summer
        # ends". The start form also carries the more useful reading: inside a
        # season it says "7 days since winter began", which describes now
        # rather than pointing away from it.
        if boundary == BOUNDARY_END:
            continue
        admitted.append(anchor)
    return admitted


def personal_anchors() -> List[Anchor]:
    """Every personal anchor. No window — the curation is the filter."""
    return [s.anchor for s in list_stored()]
