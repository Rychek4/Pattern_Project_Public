"""
Tests for utc_to_local + to_client_timestamp (core/temporal.py).

Regression guard for the UTC timestamp leak: conversation rows store
created_at via SQLite CURRENT_TIMESTAMP (always UTC, read back as a naive
datetime). Unconverted, those stamps rendered UTC wall-clock into the prompt
("Sun Aug 2, 00:59" while the temporal block correctly said Saturday Night)
and skewed replayed history in the browser. The contract now:

  - utc_to_local converts a naive-UTC row value to naive LOCAL time at the
    read boundary (ConversationManager._row_to_turn).
  - to_client_timestamp receives that naive-local value and attaches the
    server's UTC offset so the browser can render the true instant in the
    viewer's timezone.

Run: python -m pytest tests/test_client_timestamp.py  (or run this file directly)
"""

from datetime import datetime, timezone

from core.temporal import to_client_timestamp, utc_to_local


def test_none_passes_through():
    assert to_client_timestamp(None) is None
    assert utc_to_local(None) is None


def test_utc_to_local_converts_naive_utc_to_naive_local():
    utc_naive = datetime(2026, 6, 26, 18, 0, 0)
    local = utc_to_local(utc_naive)
    # Result stays naive (project convention for in-process datetimes)...
    assert local.tzinfo is None
    # ...and denotes the same instant, expressed in server-local wall clock.
    expected = (
        utc_naive.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    )
    assert local == expected


def test_utc_to_local_honors_aware_input():
    aware = datetime(2026, 6, 26, 18, 0, 0, tzinfo=timezone.utc)
    assert utc_to_local(aware) == utc_to_local(datetime(2026, 6, 26, 18, 0, 0))


def test_naive_is_treated_as_local():
    # A naive datetime (post-boundary, i.e. server-local wall clock) must be
    # emitted with an explicit UTC offset, not bare.
    naive_local = datetime(2026, 6, 26, 18, 0, 0)
    out = to_client_timestamp(naive_local)
    parsed = datetime.fromisoformat(out)
    assert parsed.utcoffset() is not None
    assert out == naive_local.astimezone().isoformat()


def test_aware_is_preserved():
    # An already-aware datetime keeps its offset and is not double-shifted.
    aware = datetime(2026, 6, 26, 18, 0, 0, tzinfo=timezone.utc)
    assert to_client_timestamp(aware) == "2026-06-26T18:00:00+00:00"


def test_full_pipeline_roundtrips_instant():
    # DB row (naive UTC) → utc_to_local → to_client_timestamp must denote the
    # SAME instant as the stored value, so the browser renders the correct
    # local time regardless of the viewer's timezone.
    stored_utc = datetime(2026, 6, 26, 18, 0, 0)
    wire = to_client_timestamp(utc_to_local(stored_utc))
    parsed = datetime.fromisoformat(wire)
    assert parsed.astimezone(timezone.utc).replace(tzinfo=None) == stored_utc


if __name__ == "__main__":
    test_none_passes_through()
    test_utc_to_local_converts_naive_utc_to_naive_local()
    test_utc_to_local_honors_aware_input()
    test_naive_is_treated_as_local()
    test_aware_is_preserved()
    test_full_pipeline_roundtrips_instant()
    print("All to_client_timestamp tests passed.")
