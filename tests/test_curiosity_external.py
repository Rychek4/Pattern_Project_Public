"""
Tests for the curiosity external-feed source (agency/curiosity/external_source.py)
and the engine's dice roll that gates it.

The external source is pure config-in/candidates-out, so these tests run
without a database. Engine roll tests use CuriosityEngine.__new__ to skip
the __init__ singleton wiring — _roll_external only touches config and random.

Run: python -m pytest tests/test_curiosity_external.py
"""

from types import SimpleNamespace

import pytest

import config
from agency.curiosity.engine import CuriosityEngine
from agency.curiosity.external_source import (
    EXTERNAL_IMPORTANCE,
    SOURCE_NAME,
    CuriosityExternalSource,
)


INTERESTS = [
    {"topic": "astronomy", "context": "new observations", "weight": 1.2},
    {"topic": "urban gardening", "context": "seasonal ideas", "weight": 0.8},
    {"topic": "football", "context": "fixtures and results", "weight": 1.0},
]


def _goal(content, source):
    return SimpleNamespace(content=content, source=source)


@pytest.fixture
def source():
    return CuriosityExternalSource()


def test_builds_candidates_from_config(source, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)

    candidates = source.get_candidates(recent_goals=[])

    assert len(candidates) == 3
    # Sorted by weight descending
    assert [c.content for c in candidates] == [
        "astronomy", "football", "urban gardening"
    ]
    top = candidates[0]
    assert top.weight == 1.2
    assert top.context == "new observations"
    assert top.category == "fresh_discovery"
    assert top.source_memory_id == 0  # activate_goal stores NULL for <= 0
    assert top.importance == EXTERNAL_IMPORTANCE


def test_repetition_guard_skips_most_recent_external_topic(source, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)
    recent = [
        _goal("some memory topic", "analyzer"),
        _goal("football", SOURCE_NAME),
        _goal("urban gardening", SOURCE_NAME),  # older external — not guarded
    ]

    candidates = source.get_candidates(recent_goals=recent)

    topics = [c.content for c in candidates]
    assert "football" not in topics
    assert "urban gardening" in topics
    assert "astronomy" in topics


def test_non_external_history_does_not_guard(source, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)
    # ai_specified goal whose content happens to match an interest
    recent = [_goal("football", "ai_specified")]

    candidates = source.get_candidates(recent_goals=recent)

    assert "football" in [c.content for c in candidates]


def test_empty_interest_list_returns_empty(source, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", [])
    assert source.get_candidates(recent_goals=[]) == []


def test_single_interest_guarded_out_returns_empty(source, monkeypatch):
    monkeypatch.setattr(
        config, "CURIOSITY_EXTERNAL_INTERESTS",
        [{"topic": "football", "context": "x", "weight": 1.0}],
    )
    recent = [_goal("football", SOURCE_NAME)]

    # Engine falls through to analyzer/isolation alternation on []
    assert source.get_candidates(recent_goals=recent) == []


def test_weight_and_context_defaults(source, monkeypatch):
    monkeypatch.setattr(
        config, "CURIOSITY_EXTERNAL_INTERESTS", [{"topic": "bare topic"}]
    )

    candidates = source.get_candidates(recent_goals=[])

    assert candidates[0].weight == 1.0
    assert candidates[0].context == "External feed interest"


# --- Engine dice roll ---------------------------------------------------


@pytest.fixture
def engine():
    # Skip __init__ — it wires DB-backed singletons the roll never touches.
    return CuriosityEngine.__new__(CuriosityEngine)


def test_roll_disabled_never_fires(engine, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_ENABLED", False)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 1.0)
    assert engine._roll_external() is False


def test_roll_no_interests_never_fires(engine, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_ENABLED", True)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", [])
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 1.0)
    assert engine._roll_external() is False


def test_roll_chance_bounds(engine, monkeypatch):
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_ENABLED", True)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)

    # random.random() ∈ [0, 1): chance 1.0 always hits, 0.0 never does
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 1.0)
    assert engine._roll_external() is True

    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 0.0)
    assert engine._roll_external() is False


class _FakeLedger:
    """Just enough ledger for _select_new_goal, no database."""

    def __init__(self, history):
        self._history = history
        self.activated = None

    def get_excluded_memory_ids(self):
        return set()

    def get_goal_history(self, limit=20):
        return self._history

    def activate_goal(self, candidate, source=None):
        self.activated = (candidate, source)
        return SimpleNamespace(
            id=1,
            content=candidate.content,
            category=candidate.category,
            context=candidate.context,
            activated_at=None,
        )


def test_select_new_goal_external_hit_end_to_end(engine, monkeypatch):
    """On a dice-roll hit, an interest is activated with source='external',
    the guard excludes the last external topic, and the analyzer is never
    consulted."""
    from agency.curiosity.selector import get_curiosity_selector

    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_ENABLED", True)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_INTERESTS", INTERESTS)
    monkeypatch.setattr(config, "CURIOSITY_EXTERNAL_CHANCE", 1.0)

    engine._ledger = _FakeLedger(history=[_goal("football", SOURCE_NAME)])
    engine._analyzer = None  # would raise if the memory pipeline were touched
    engine._selector = get_curiosity_selector()  # real selector — pure

    goal = engine._select_new_goal()

    candidate, source = engine._ledger.activated
    assert source == "external"
    assert candidate.content in {"astronomy", "urban gardening"}
    assert goal.content == candidate.content
