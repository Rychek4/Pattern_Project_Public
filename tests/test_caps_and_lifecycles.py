"""
Phase 4 (Track A) — Caps & lifecycles: active thoughts, growth threads,
projects, budget limiters.

Covers plan bullets for tests/test_caps_and_lifecycles.py:
- active thoughts: <=5, unique ranks/slugs, over-cap archived to history
  before delete (read-path trim), set_all archive + timestamp preservation
- growth threads: <=5 active enforced ONLY on the create branch (assert +
  document), stage_changed_at moves only on real change
- projects: sort_order MAX+1, reorder set-equality guard, active cap read
  once at construction
- limiters: daily reset on date change, debit, min(remaining, 3),
  fail-to-zero paths
"""

from datetime import date, datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
import agency.web_search_limiter as wsl_mod  # noqa: E402
import agency.web_fetch_limiter as wfl_mod  # noqa: E402
from agency.active_thoughts.manager import ActiveThoughtsManager  # noqa: E402
from agency.growth_threads.manager import GrowthThreadManager, MAX_ACTIVE_THREADS  # noqa: E402
from agency.projects.manager import ProjectManager  # noqa: E402
from agency.web_search_limiter import WebSearchLimiter  # noqa: E402
from agency.web_fetch_limiter import WebFetchLimiter  # noqa: E402


def thought(rank, slug=None, topic=None, elaboration=None):
    return {
        "rank": rank,
        "slug": slug or f"slug-{rank}",
        "topic": topic or f"topic {rank}",
        "elaboration": elaboration or f"thinking about {rank}",
    }


# ---------------------------------------------------------------------------
# Active thoughts
# ---------------------------------------------------------------------------

@pytest.fixture
def thoughts(fresh_db):
    return ActiveThoughtsManager()


def test_set_all_happy_path_and_order(thoughts):
    ok, err = thoughts.set_all([thought(r) for r in (3, 1, 2)])
    assert ok and err is None
    got = thoughts.get_all()
    assert [t.rank for t in got] == [1, 2, 3]
    assert thoughts.count() == 3
    assert thoughts.get_by_rank(2).slug == "slug-2"
    assert thoughts.get_by_slug("slug-3").rank == 3


@pytest.mark.parametrize(
    "bad,fragment",
    [
        ([thought(r) for r in range(1, 7)], "Maximum 5"),          # over cap
        ([thought(1), thought(1, slug="other")], "Duplicate rank"),
        ([thought(1), thought(2, slug="slug-1")], "Duplicate slug"),
        ([thought(0)], "rank must be 1-5"),
        ([thought(6)], "rank must be 1-5"),
        ([{"rank": 1, "slug": "s", "topic": "t"}], "missing required field"),
        ([{"rank": 1, "slug": "s", "topic": "t", "elaboration": ""}], "empty"),
        ("not a list", "must be a list"),
    ],
)
def test_set_all_validation(thoughts, bad, fragment):
    ok, err = thoughts.set_all(bad)
    assert ok is False
    assert fragment in err


def test_set_all_archives_previous_to_history(thoughts, fresh_db):
    thoughts.set_all([thought(1), thought(2)])
    thoughts.set_all([thought(1, slug="fresh")])

    hist = fresh_db.execute(
        "SELECT slug FROM active_thoughts_history ORDER BY id ASC", fetch=True
    )
    assert [h["slug"] for h in hist] == ["slug-1", "slug-2"]
    assert thoughts.count() == 1


def test_set_all_preserves_timestamps_for_unchanged(thoughts, fresh_db):
    thoughts.set_all([thought(1)])
    before = fresh_db.execute(
        "SELECT created_at, updated_at FROM active_thoughts", fetch=True
    )[0]

    # Same content, new rank only -> created_at AND updated_at preserved.
    thoughts.set_all([thought(2, slug="slug-1", topic="topic 1",
                              elaboration="thinking about 1")])
    same = fresh_db.execute(
        "SELECT created_at, updated_at FROM active_thoughts", fetch=True
    )[0]
    assert same["created_at"] == before["created_at"]
    assert same["updated_at"] == before["updated_at"]

    # Content change -> updated_at moves, created_at stays.
    thoughts.set_all([thought(2, slug="slug-1", topic="new topic",
                              elaboration="thinking about 1")])
    changed = fresh_db.execute(
        "SELECT created_at, updated_at FROM active_thoughts", fetch=True
    )[0]
    assert changed["created_at"] == before["created_at"]
    assert changed["updated_at"] != before["updated_at"]


def test_read_path_trim_archives_over_cap_rows(thoughts, fresh_db):
    now = datetime.now().isoformat()
    for r in range(1, 8):  # 7 rows, ranks 1..7 (pre-cap legacy state)
        fresh_db.execute(
            """
            INSERT INTO active_thoughts
            (rank, slug, topic, elaboration, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (r, f"s{r}", f"t{r}", f"e{r}", now, now),
        )

    got = thoughts.get_all()
    assert [t.rank for t in got] == [1, 2, 3, 4, 5]

    # Rows 6-7 archived to history (recoverable), then deleted.
    left = fresh_db.execute("SELECT COUNT(*) AS c FROM active_thoughts", fetch=True)
    assert left[0]["c"] == 5
    hist = fresh_db.execute(
        "SELECT slug FROM active_thoughts_history ORDER BY rank ASC", fetch=True
    )
    assert [h["slug"] for h in hist] == ["s6", "s7"]


def test_clear_all_archives(thoughts, fresh_db):
    thoughts.set_all([thought(1)])
    assert thoughts.clear_all() is True
    assert thoughts.count() == 0
    hist = fresh_db.execute(
        "SELECT COUNT(*) AS c FROM active_thoughts_history", fetch=True
    )
    assert hist[0]["c"] == 1


# ---------------------------------------------------------------------------
# Growth threads
# ---------------------------------------------------------------------------

@pytest.fixture
def threads(fresh_db):
    return GrowthThreadManager()


def test_growth_thread_create_cap(threads):
    for i in range(MAX_ACTIVE_THREADS):
        ok, err = threads.set(f"thread-{i}", "seed", f"FOCUS: t{i}")
        assert ok, err
    ok, err = threads.set("one-too-many", "seed", "FOCUS: overflow")
    assert ok is False
    assert f"Maximum {MAX_ACTIVE_THREADS} active threads" in err

    # Non-active stages are exempt from the cap.
    ok, err = threads.set("parked", "dormant", "FOCUS: parked")
    assert ok, err


def test_growth_thread_cap_not_enforced_on_update(threads):
    """Documented gap: the cap guards only the CREATE branch. Reactivating an
    existing dormant thread while 5 are active slips past it -> 6 active."""
    for i in range(MAX_ACTIVE_THREADS):
        assert threads.set(f"thread-{i}", "seed", f"FOCUS: t{i}")[0]
    assert threads.set("parked", "dormant", "FOCUS: parked")[0]

    ok, err = threads.set("parked", "growing", "FOCUS: reactivated")
    assert ok is True  # current behavior: no cap check on the update branch
    assert len(threads.get_active()) == MAX_ACTIVE_THREADS + 1


def test_stage_changed_at_moves_only_on_real_change(threads):
    threads.set("t", "seed", "FOCUS: v1")
    first = threads.get_by_slug("t")

    # Content-only update: stage_changed_at frozen.
    threads.set("t", "seed", "FOCUS: v2")
    same_stage = threads.get_by_slug("t")
    assert same_stage.stage_changed_at == first.stage_changed_at
    assert same_stage.content == "FOCUS: v2"

    # Real stage transition: stage_changed_at moves.
    threads.set("t", "growing", "FOCUS: v3")
    moved = threads.get_by_slug("t")
    assert moved.stage == "growing"
    assert moved.stage_changed_at >= first.stage_changed_at
    assert moved.stage_changed_at == moved.updated_at


def test_growth_thread_validation_and_remove(threads):
    ok, err = threads.set("x", "blooming", "FOCUS: x")
    assert not ok and "Invalid stage" in err
    ok, err = threads.set("", "seed", "FOCUS: x")
    assert not ok
    ok, err = threads.set("x", "seed", "")
    assert not ok

    threads.set("gone", "seed", "FOCUS: gone")
    ok, err = threads.remove("gone")
    assert ok
    ok, err = threads.remove("gone")
    assert not ok and "No growth thread" in err


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

@pytest.fixture
def projects(fresh_db, monkeypatch):
    # Cap is read ONCE at construction — patch before building the manager.
    monkeypatch.setattr(config, "PROJECTS_MAX_ACTIVE", 1)
    return ProjectManager()


def test_project_cap_and_action_sort_order(projects):
    proj, err = projects.create("Garden", "grow things", actions=["dig", "plant", "water"])
    assert err is None
    assert [a.sort_order for a in proj.actions] == [0, 1, 2]

    # Active cap (read at construction) blocks a second project.
    other, err = projects.create("Second", "nope")
    assert other is None and "Maximum 1 active project" in err

    # add_action appends at MAX+1.
    aid, err = projects.add_action(proj.id, "harvest")
    assert err is None
    got = projects.get(proj.id)
    assert [(a.description, a.sort_order) for a in got.actions][-1] == ("harvest", 3)


def test_project_cap_frozen_at_construction(fresh_db, monkeypatch):
    """Documented behavior: ProjectManager snapshots PROJECTS_MAX_ACTIVE in
    __init__; later config changes don't affect an existing instance."""
    monkeypatch.setattr(config, "PROJECTS_MAX_ACTIVE", 1)
    pm = ProjectManager()
    monkeypatch.setattr(config, "PROJECTS_MAX_ACTIVE", 5)
    pm.create("A", "a")
    proj, err = pm.create("B", "b")
    assert proj is None and "Maximum 1" in err  # still the constructor value


def test_reorder_set_equality_guard(projects):
    proj, _ = projects.create("P", "p", actions=["a", "b", "c"])
    ids = [a.id for a in proj.actions]

    # Wrong id set -> rejected.
    ok, err = projects.reorder_actions(proj.id, ids[:2])
    assert not ok and "don't match" in err
    ok, err = projects.reorder_actions(proj.id, ids + [999])
    assert not ok

    # Full permutation -> accepted, orders reassigned 0..n-1 in given order.
    ok, err = projects.reorder_actions(proj.id, list(reversed(ids)))
    assert ok, err
    got = projects.get(proj.id)
    assert [a.id for a in got.actions] == list(reversed(ids))
    assert [a.sort_order for a in got.actions] == [0, 1, 2]


def test_pause_frees_active_slot(projects):
    proj, _ = projects.create("A", "a")
    blocked, err = projects.create("B", "b")
    assert blocked is None

    ok, err = projects.pause(proj.id)
    assert ok, err
    second, err = projects.create("B", "b")
    assert err is None and second is not None


# ---------------------------------------------------------------------------
# Budget limiters
# ---------------------------------------------------------------------------

class _TomorrowDate(date):
    @classmethod
    def today(cls):
        return date.today() + timedelta(days=1)


@pytest.fixture
def search_limiter(fresh_db, monkeypatch):
    monkeypatch.setattr(wsl_mod, "_limiter", None)
    monkeypatch.setattr(config, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(config, "WEB_SEARCH_TOTAL_ALLOWED_PER_DAY", 5)
    monkeypatch.setattr(config, "WEB_SEARCH_MAX_USES_PER_REQUEST", 3)
    return WebSearchLimiter()


def test_limiter_debit_and_min_rule(search_limiter):
    lim = search_limiter
    assert lim.get_remaining() == 5
    assert lim.get_usage() == (0, 5)
    assert lim.get_max_for_request() == 3      # min(5, 3)
    assert lim.is_available() is True

    assert lim.record_usage(3) == 3
    assert lim.get_remaining() == 2
    assert lim.get_max_for_request() == 2      # min(2, 3)

    assert lim.record_usage(2) == 5
    assert lim.get_remaining() == 0
    assert lim.get_max_for_request() == 0
    assert lim.is_available() is False


def test_limiter_daily_reset_on_date_change(search_limiter, fresh_db, monkeypatch):
    lim = search_limiter
    lim.record_usage(4)
    assert lim.get_remaining() == 1

    # Midnight passes: date.today() moves -> counter resets to a full budget.
    monkeypatch.setattr(wsl_mod, "date", _TomorrowDate)
    assert lim.get_remaining() == 5
    assert fresh_db.get_state("web_search_daily_count") == 0
    assert fresh_db.get_state("web_search_last_reset_date") == \
        _TomorrowDate.today().isoformat()


def test_limiter_disabled_flag(search_limiter, monkeypatch):
    monkeypatch.setattr(config, "WEB_SEARCH_ENABLED", False)
    assert search_limiter.is_available() is False


def test_limiter_fails_to_zero_on_db_error(search_limiter):
    """Documented fail-safe: any storage error reads as 'no budget left'.
    (Phase 6 will ask for a ledger signal here; today it is log-only.)"""

    class _Broken:
        def get_state(self, *a, **k):
            raise RuntimeError("db down")

        def set_state(self, *a, **k):
            raise RuntimeError("db down")

    search_limiter._db = _Broken()
    assert search_limiter.get_remaining() == 0
    assert search_limiter.get_max_for_request() == 0
    assert search_limiter.is_available() is False
    assert search_limiter.record_usage(1) == 0
    assert search_limiter.get_usage()[0] == 0


def test_web_fetch_limiter_mirrors_search_limiter(fresh_db, monkeypatch):
    monkeypatch.setattr(wfl_mod, "_limiter", None, raising=False)
    monkeypatch.setattr(config, "WEB_FETCH_ENABLED", True)
    monkeypatch.setattr(config, "WEB_FETCH_TOTAL_ALLOWED_PER_DAY", 4)
    lim = WebFetchLimiter()

    assert lim.get_remaining() == 4
    lim.record_usage(3)
    assert lim.get_remaining() == 1
    assert lim.is_available() is True
    lim.record_usage(1)
    assert lim.is_available() is False
    # Separate state keys from the search limiter.
    assert fresh_db.get_state("web_fetch_daily_count") == 4
    assert fresh_db.get_state("web_search_daily_count") is None
