"""
Curiosity: candidate rules, weights, cooldowns, rotation.

Covers:
- dormant (>7d accessed / >2d never-accessed) and fresh (<48h) eligibility
  windows, importance floors, weight formulas
- cooldown table (explored 4+8n capped 48 / deferred 2 / declined 72)
- exclusion set (active goal + unexpired cooldowns)
- single-active goal supersession
- source alternation (isolation miss falls back without consuming the turn)
- deterministic _weighted_random via a patched random module

The analyzer hard-codes datetime.now(), so memory timestamps are seeded
relative to the real clock (with margins) rather than patching it.

KNOWN FLAKE: this module fails intermittently (~1 run in 3), and a different
test fails each time — the source-alternation ones most often. It is not
environmental. CuriosityLedger.get_goal_history() orders by activated_at
alone, and SQLite's CURRENT_TIMESTAMP has one-second granularity, so every
goal a test creates ties and "most recent" resolves arbitrarily. Do not
paper over it here by sleeping or by handing the tests distinct timestamps —
that hides an ordering bug that also affects real use.
"""

from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
import agency.curiosity.analyzer as analyzer_mod  # noqa: E402
import agency.curiosity.ledger as ledger_mod  # noqa: E402
import agency.curiosity.selector as selector_mod  # noqa: E402
from agency.curiosity.analyzer import CuriosityAnalyzer, CuriosityCandidate  # noqa: E402
from agency.curiosity.ledger import CuriosityLedger, GoalStatus  # noqa: E402
from agency.curiosity.selector import CuriositySelector  # noqa: E402


def _ts(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def add_memory(db, content, importance, *, created_ago=None, accessed_ago=None,
               category="episodic"):
    """Insert a memory row with timestamps relative to real now.

    created_ago/accessed_ago are timedeltas into the past. A one-minute
    margin is added so integer .days math in the analyzer is stable.
    """
    now = datetime.now()
    margin = timedelta(minutes=1)
    created = now - ((created_ago or timedelta(days=30)) + margin)
    accessed = now - (accessed_ago + margin) if accessed_ago is not None else None
    db.execute(
        """
        INSERT INTO memories
        (content, embedding, importance, memory_category, created_at,
         content_changed_at, last_accessed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (content, b"\x00" * 16, importance, category, _ts(created),
         _ts(created), _ts(accessed) if accessed else None),
    )
    return db.execute(
        "SELECT id FROM memories ORDER BY id DESC LIMIT 1", fetch=True
    )[0]["id"]


@pytest.fixture
def analyzer(fresh_db):
    return CuriosityAnalyzer()


@pytest.fixture
def ledger(fresh_db):
    return CuriosityLedger()


def cand(content="topic", memory_id=0, weight=1.0):
    return CuriosityCandidate(
        content=content, source_memory_id=memory_id, weight=weight,
        category="dormant_revival", context=content, last_discussed=None,
        importance=0.5,
    )


# ---------------------------------------------------------------------------
# Dormant eligibility windows
# ---------------------------------------------------------------------------

def test_dormant_includes_long_unaccessed(fresh_db, analyzer):
    mid = add_memory(fresh_db, "old topic", 0.5, accessed_ago=timedelta(days=8))
    got = analyzer._get_dormant_candidates(set())
    assert [c.source_memory_id for c in got] == [mid]
    assert got[0].category == "dormant_revival"


def test_dormant_excludes_recently_accessed(fresh_db, analyzer):
    add_memory(fresh_db, "seen lately", 0.9, accessed_ago=timedelta(days=6))
    assert analyzer._get_dormant_candidates(set()) == []


def test_dormant_includes_never_accessed_old_enough(fresh_db, analyzer):
    mid = add_memory(fresh_db, "unread", 0.5, created_ago=timedelta(days=3))
    assert [c.source_memory_id for c in analyzer._get_dormant_candidates(set())] == [mid]


def test_dormant_excludes_never_accessed_too_new(fresh_db, analyzer):
    add_memory(fresh_db, "brand new", 0.9, created_ago=timedelta(days=1))
    assert analyzer._get_dormant_candidates(set()) == []


def test_dormant_importance_floor(fresh_db, analyzer):
    add_memory(fresh_db, "trivial", 0.39, accessed_ago=timedelta(days=10))
    keep = add_memory(fresh_db, "at floor", 0.40, accessed_ago=timedelta(days=10))
    got = analyzer._get_dormant_candidates(set())
    assert [c.source_memory_id for c in got] == [keep]


def test_dormant_weight_formula(fresh_db, analyzer):
    # 14 days dormant, importance 0.6, factual:
    # (min(14/7, 3) * 1.5 + 0.6 * 2.0) * 1.2 = (3.0 + 1.2) * 1.2 = 5.04
    add_memory(fresh_db, "factual dormant", 0.6,
               accessed_ago=timedelta(days=14), category="factual")
    got = analyzer._get_dormant_candidates(set())
    assert got[0].weight == pytest.approx(5.04, rel=1e-6)


def test_dormant_weight_dormancy_capped_at_3x(fresh_db, analyzer):
    # 100 days dormant, importance 0.5, episodic:
    # min(100/7, 3) = 3 -> 3 * 1.5 + 0.5 * 2.0 = 5.5 (no factual boost)
    add_memory(fresh_db, "ancient", 0.5, accessed_ago=timedelta(days=100))
    got = analyzer._get_dormant_candidates(set())
    assert got[0].weight == pytest.approx(5.5, rel=1e-6)


# ---------------------------------------------------------------------------
# Fresh eligibility windows
# ---------------------------------------------------------------------------

def test_fresh_includes_recent_at_floor(fresh_db, analyzer):
    mid = add_memory(fresh_db, "new discovery", 0.5, created_ago=timedelta(hours=24))
    got = analyzer._get_fresh_candidates(set())
    assert [c.source_memory_id for c in got] == [mid]
    assert got[0].category == "fresh_discovery"


def test_fresh_excludes_below_floor(fresh_db, analyzer):
    add_memory(fresh_db, "meh", 0.45, created_ago=timedelta(hours=24))
    assert analyzer._get_fresh_candidates(set()) == []


def test_fresh_excludes_older_than_48h_but_dormant_covers_it(fresh_db, analyzer):
    """No dead zone: a 50h-old never-accessed memory has aged out of fresh
    but already qualifies as dormant (never-accessed min age is 2 days)."""
    mid = add_memory(fresh_db, "just aged out", 0.9, created_ago=timedelta(hours=50))
    assert analyzer._get_fresh_candidates(set()) == []
    assert [c.source_memory_id for c in analyzer._get_dormant_candidates(set())] == [mid]


def test_fresh_weight_formula(fresh_db, analyzer):
    # 24h old, importance 0.8, episodic:
    # ((48-24)/48) * 1.8 + 0.8 * 2.0 = 0.9 + 1.6 = 2.5
    add_memory(fresh_db, "fresh weighted", 0.8, created_ago=timedelta(hours=24))
    got = analyzer._get_fresh_candidates(set())
    assert got[0].weight == pytest.approx(2.5, rel=1e-2)


def test_get_candidates_respects_exclusions_and_merges(fresh_db, analyzer):
    dormant_id = add_memory(fresh_db, "dormant one", 0.6,
                            accessed_ago=timedelta(days=10))
    fresh_id = add_memory(fresh_db, "fresh one", 0.8,
                          created_ago=timedelta(hours=10))
    got = analyzer.get_candidates(set())
    assert {c.source_memory_id for c in got} == {dormant_id, fresh_id}

    got = analyzer.get_candidates({dormant_id})
    assert {c.source_memory_id for c in got} == {fresh_id}


def test_fallback_candidate_shape(analyzer):
    fb = analyzer.get_fallback_candidate()
    assert fb.category == "depth_seeking"
    assert fb.source_memory_id == 0
    assert fb.weight == 1.0


# ---------------------------------------------------------------------------
# Ledger: cooldown table, exclusions, single-active supersession
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status,interactions,expected",
    [
        (GoalStatus.EXPLORED, 0, 4),
        (GoalStatus.EXPLORED, 2, 20),
        (GoalStatus.EXPLORED, 5, 44),
        (GoalStatus.EXPLORED, 6, 48),   # 4 + 48 = 52 -> capped at 48
        (GoalStatus.EXPLORED, 100, 48),
        (GoalStatus.DEFERRED, 0, 2),
        (GoalStatus.DECLINED, 0, 72),
    ],
)
def test_cooldown_hours_table(ledger, status, interactions, expected):
    assert ledger._get_cooldown_hours(status, interactions) == expected


def test_resolve_goal_writes_scaled_cooldown(ledger):
    goal = ledger.activate_goal(cand("explore me", memory_id=11), source="analyzer")
    ledger.increment_interaction(goal.id)
    ledger.increment_interaction(goal.id)
    ledger.resolve_goal(goal.id, GoalStatus.EXPLORED, notes="went well")

    hist = ledger.get_goal_history(limit=1)[0]
    assert hist.status == GoalStatus.EXPLORED
    assert hist.outcome_notes == "went well"
    # 4 + 2*8 = 20h cooldown from resolution time.
    delta = hist.cooldown_until - hist.resolved_at
    assert delta == timedelta(hours=20)


def test_resolve_to_active_is_rejected(ledger):
    with pytest.raises(ValueError):
        ledger.resolve_goal(1, GoalStatus.ACTIVE)


def test_single_active_goal_supersession(ledger):
    first = ledger.activate_goal(cand("first", memory_id=1), source="analyzer")
    second = ledger.activate_goal(cand("second", memory_id=2), source="analyzer")

    active = ledger.get_active_goal()
    assert active.id == second.id

    history = {g.id: g for g in ledger.get_goal_history()}
    assert history[first.id].status == GoalStatus.DECLINED
    assert history[first.id].outcome_notes == "Superseded by new goal"
    # Exactly one active goal, ever.
    rows = [g for g in history.values() if g.status == GoalStatus.ACTIVE]
    assert len(rows) == 1


def test_exclusion_set_active_and_cooldown(fresh_db, ledger):
    active = ledger.activate_goal(cand("a", memory_id=101), source="analyzer")
    cooled = ledger.activate_goal(cand("b", memory_id=102), source="analyzer")
    # NOTE: activating `cooled` superseded `active` -> declined WITHOUT a
    # cooldown_until (supersession sets no cooldown); resolve `cooled`
    # explicitly to give it one.
    ledger.resolve_goal(cooled.id, GoalStatus.DECLINED)

    excluded = ledger.get_excluded_memory_ids()
    assert 102 in excluded            # declined with 72h cooldown
    assert 101 not in excluded        # superseded rows carry no cooldown

    # Expire the cooldown -> memory becomes eligible again.
    past = (datetime.now() - timedelta(hours=1)).isoformat()
    fresh_db.execute(
        "UPDATE curiosity_goals SET cooldown_until = ? WHERE id = ?",
        (past, cooled.id),
    )
    assert 102 not in ledger.get_excluded_memory_ids()


# ---------------------------------------------------------------------------
# Selector: deterministic weighted random
# ---------------------------------------------------------------------------

class _ScriptedRandom:
    def __init__(self, values):
        self._values = list(values)

    def random(self):
        return self._values.pop(0)


def test_selector_empty_returns_fallback():
    got = CuriositySelector().select([])
    assert got.category == "depth_seeking"


def test_selector_single_candidate_returned_directly():
    only = cand("only")
    assert CuriositySelector().select([only]) is only


def test_weighted_random_deterministic(monkeypatch):
    a, b = cand("a", weight=3.0), cand("b", weight=1.0)  # probs 0.75 / 0.25
    sel = CuriositySelector()

    monkeypatch.setattr(selector_mod, "random", _ScriptedRandom([0.5]))
    assert sel.select([a, b]) is a

    monkeypatch.setattr(selector_mod, "random", _ScriptedRandom([0.8]))
    assert sel.select([a, b]) is b


def test_weighted_random_clamps_nonpositive_weights(monkeypatch):
    a, b = cand("a", weight=0.0), cand("b", weight=1.0)
    sel = CuriositySelector()
    # Zero weight is clamped to 0.01, so a remains (barely) selectable.
    monkeypatch.setattr(selector_mod, "random", _ScriptedRandom([0.001]))
    assert sel.select([a, b]) is a
    monkeypatch.setattr(selector_mod, "random", _ScriptedRandom([0.5]))
    assert sel.select([a, b]) is b


# ---------------------------------------------------------------------------
# Engine: source alternation
# ---------------------------------------------------------------------------

@pytest.fixture
def engine(fresh_db, monkeypatch):
    monkeypatch.setattr(analyzer_mod, "_analyzer", None)
    monkeypatch.setattr(selector_mod, "_selector", None)
    monkeypatch.setattr(ledger_mod, "_ledger", None)
    monkeypatch.setattr(config, "CURIOSITY_ISOLATION_ENABLED", True)
    # Pin the external-feed dice roll OFF: it fires before the
    # analyzer/isolation alternation (engine._roll_external), so at its
    # default 0.2 chance it randomly intercepted selections and made this
    # module's alternation/fallback assertions flaky. External-source
    # behavior has its own suite (test_curiosity_external.py).
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 0.0)
    from agency.curiosity.engine import CuriosityEngine
    return CuriosityEngine()


def test_next_source_alternation(engine, ledger):
    # Empty history -> analyzer first.
    assert engine._next_source() == "analyzer"

    ledger.activate_goal(cand("x", memory_id=1), source="analyzer")
    assert engine._next_source() == "isolation"

    ledger.activate_goal(cand("y", memory_id=2), source="isolation")
    assert engine._next_source() == "analyzer"

    # Non-isolation sources (ai_specified / NULL) also prefer isolation next.
    ledger.activate_goal(cand("z", memory_id=3), source="ai_specified")
    assert engine._next_source() == "isolation"


def test_next_source_disabled_flag(engine, ledger, monkeypatch):
    ledger.activate_goal(cand("x", memory_id=1), source="analyzer")
    monkeypatch.setattr(config, "CURIOSITY_ISOLATION_ENABLED", False)
    assert engine._next_source() == "analyzer"


def test_isolation_miss_falls_back_without_consuming_turn(
    engine, fresh_db, ledger, monkeypatch
):
    # Last activation was analyzer -> next preference is isolation.
    # (memory_id 999 so the resolved goal's cooldown can't shadow the real
    # memory row inserted below, whose id will be 1.)
    prev = ledger.activate_goal(cand("prior", memory_id=999), source="analyzer")
    ledger.resolve_goal(prev.id, GoalStatus.EXPLORED)

    # Isolation source comes up empty (cold cache / no noise points).
    class _EmptyIsolation:
        def get_candidates(self, exclusions):
            return []

    monkeypatch.setattr(
        "agency.curiosity.isolation_source.get_curiosity_isolation_source",
        lambda: _EmptyIsolation(),
    )
    # Analyzer has something to offer.
    add_memory(fresh_db, "dormant fallback topic", 0.6,
               accessed_ago=timedelta(days=10))

    goal = engine._select_new_goal()
    assert goal.source == "analyzer"
    assert goal.content == "dormant fallback topic"
    # The alternation flag was NOT consumed: next cycle still tries isolation.
    assert engine._next_source() == "isolation"


def test_engine_fallback_goal_when_nothing_qualifies(engine, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_ISOLATION_ENABLED", False)
    goal = engine.get_current_goal()
    assert goal is not None
    assert goal.category == "depth_seeking"
    # And it is now the persisted single active goal.
    assert engine.get_current_goal().id == goal.id
