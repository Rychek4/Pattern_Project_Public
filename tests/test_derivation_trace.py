"""
Tests for derivation traces on inferred memories.

Covers the extractor's DERIVATION line parsing, storage round-trip through
VectorStore.add_memory, the dedup interactions (REFRESH keeps the existing
derivation, SUPERSEDE replaces it — even with NULL), and prompt formatting
(the "(derived from: ...)" line and the framing sentence that appears only
when a derivation is visible).

Run: python -m pytest tests/test_derivation_trace.py

Uses the same fixture approach as test_memory_dedup.py: a real temp SQLite
database with the full schema, embeddings faked with unit vectors at
controlled angles so cosine similarities are exact.
"""

import math
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Other test modules in this suite stub sys.modules["core"]/["core.logger"]
# with bare fakes to import LLM clients in isolation. This module needs the
# real packages, so drop any stubs left behind by earlier collection.
for _mod in ("core", "core.logger"):
    _m = sys.modules.get(_mod)
    if _m is not None and not hasattr(_m, "__file__"):
        del sys.modules[_mod]

import config  # noqa: E402
from core.database import init_database  # noqa: E402
from memory.extractor import MemoryExtractor  # noqa: E402
from memory.vector_store import (  # noqa: E402
    Memory,
    MemorySearchResult,
    VectorStore,
)
from prompt_builder.sources.semantic_memory import SemanticMemorySource  # noqa: E402

DIM = 8


def vec_at(angle_cos: float) -> np.ndarray:
    """Unit vector whose cosine similarity to vec_at(1.0) is angle_cos."""
    theta = math.acos(angle_cos)
    v = np.zeros(DIM, dtype=np.float32)
    v[0] = math.cos(theta)
    v[1] = math.sin(theta)
    return v


BASE = vec_at(1.0)
ORTHOGONAL = np.eye(DIM, dtype=np.float32)[2]
REVISION = vec_at(0.90)  # factual supersede band (0.85 <= sim < 0.95)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """VectorStore on a fresh temp database with fake embeddings."""
    init_database(tmp_path / "test.db")

    registry = {}

    def fake_get_embedding(text):
        return registry[text]

    monkeypatch.setattr("memory.vector_store.get_embedding", fake_get_embedding)
    monkeypatch.setattr("memory.vector_store.is_model_loaded", lambda: True)

    vs = VectorStore(embedding_dimensions=DIM)
    vs._test_registry = registry
    return vs


def add(store, content, vector, **kwargs):
    store._test_registry[content] = vector
    defaults = dict(
        source_conversation_ids=[1, 2],
        importance=0.5,
        memory_type="fact",
        decay_category="standard",
        memory_category="factual",
    )
    defaults.update(kwargs)
    return store.add_memory(content=content, **defaults)


def get_row(store, memory_id):
    from core.database import get_database
    return get_database().execute(
        "SELECT * FROM memories WHERE id = ?", (memory_id,), fetch=True
    )[0]


# =============================================================================
# Extractor parsing
# =============================================================================

EPISODIC_SECTION = """
MEMORY: I decided to prepare a cost comparison of the two caterers for Alex and Jordan.
DERIVATION: Alex and Jordan are choosing between two caterers; the guest count is around 80
IMPORTANCE: 5
TYPE: event
TOPIC: Caterer comparison

MEMORY: Alex and I debugged a circular import together.
IMPORTANCE: 6
TYPE: event
TOPIC: Flask debugging
"""

FACTUAL_SECTION = """
FACT: Alex likely prefers command-line tools over GUIs
DERIVATION: Alex uses vim; Alex described GUI database clients as clutter
IMPORTANCE: 4
TYPE: preference

FACT: Alex is 32 years old
IMPORTANCE: 6
TYPE: fact
"""


@pytest.fixture
def extractor():
    return MemoryExtractor()


def test_parse_episodic_derivation(extractor):
    memories = extractor._parse_episodic_section(EPISODIC_SECTION, [1, 2])
    assert len(memories) == 2
    assert memories[0].derivation == (
        "Alex and Jordan are choosing between two caterers; "
        "the guest count is around 80"
    )
    # Direct record carries no derivation — and the previous memory's
    # derivation must not leak onto it.
    assert memories[1].derivation is None


def test_parse_factual_derivation(extractor):
    facts = extractor._parse_factual_section(FACTUAL_SECTION, [1, 2])
    assert len(facts) == 2
    assert facts[0].derivation == (
        "Alex uses vim; Alex described GUI database clients as clutter"
    )
    assert facts[1].derivation is None


def test_parse_empty_derivation_is_none(extractor):
    section = "MEMORY: Something happened.\nDERIVATION:\nIMPORTANCE: 5\nTYPE: event\n"
    memories = extractor._parse_episodic_section(section, [1])
    assert memories[0].derivation is None


# =============================================================================
# Storage round-trip and dedup interactions
# =============================================================================

def test_derivation_stored_and_retrieved(store):
    mid = add(store, "Alex likely prefers CLIs", BASE,
              derivation="Alex uses vim; Alex dislikes GUI clutter")
    row = get_row(store, mid)
    assert row["derivation"] == "Alex uses vim; Alex dislikes GUI clutter"

    # And it comes back on the Memory object through search
    store._test_registry["query"] = BASE
    results = store.search("query", limit=5, dry_run=True)
    assert results[0].memory.derivation == "Alex uses vim; Alex dislikes GUI clutter"


def test_derivation_null_by_default(store):
    mid = add(store, "Alex is 32", BASE)
    assert get_row(store, mid)["derivation"] is None


def test_refresh_keeps_existing_derivation(store):
    mid = add(store, "Alex likely prefers CLIs", BASE,
              derivation="Alex uses vim")
    # Exact duplicate (sim 1.0 >= exact threshold) → REFRESH; the restated
    # version's derivation (even None) must not overwrite the original.
    mid2 = add(store, "Alex likely prefers CLIs.", BASE, derivation=None)
    assert mid2 == mid
    assert get_row(store, mid)["derivation"] == "Alex uses vim"


def test_supersede_replaces_derivation(store):
    mid = add(store, "Alex likely prefers CLIs", BASE,
              derivation="Alex uses vim")
    mid2 = add(store, "Alex now prefers GUI tools", REVISION,
               derivation="Alex switched to a visual IDE last month")
    assert mid2 == mid
    assert get_row(store, mid)["derivation"] == (
        "Alex switched to a visual IDE last month"
    )


def test_supersede_clears_derivation_when_new_has_none(store):
    # Old grounds must not survive under a revised conclusion.
    mid = add(store, "Alex likely prefers CLIs", BASE,
              derivation="Alex uses vim")
    add(store, "Alex prefers GUI tools", REVISION, derivation=None)
    assert get_row(store, mid)["derivation"] is None


# =============================================================================
# Prompt formatting
# =============================================================================

def make_result(content, derivation=None, category="factual"):
    memory = Memory(
        id=1,
        content=content,
        embedding=BASE,
        source_conversation_ids=[1],
        source_session_id=None,
        created_at=datetime.now(),
        last_accessed_at=None,
        access_count=0,
        source_timestamp=None,
        content_changed_at=datetime.now(),
        decay_category="standard",
        importance=0.5,
        memory_type="fact",
        memory_category=category,
        derivation=derivation,
    )
    return MemorySearchResult(
        memory=memory,
        semantic_score=0.5,
        importance_score=0.5,
        freshness_score=0.5,
        combined_score=0.5,
    )


def test_format_includes_derivation_and_framing():
    source = SemanticMemorySource()
    result = make_result(
        "Alex likely prefers CLIs",
        derivation="Alex uses vim; Alex dislikes GUI clutter",
    )
    lines = source._format_standard([], [result], [])
    text = "\n".join(lines)
    assert "(derived from: Alex uses vim; Alex dislikes GUI clutter)" in text
    assert "re-derive" in text  # framing sentence present


def test_format_omits_framing_without_derivations():
    source = SemanticMemorySource()
    result = make_result("Alex is 32")
    lines = source._format_standard([], [result], [])
    text = "\n".join(lines)
    assert "derived from" not in text
    assert "re-derive" not in text


# =============================================================================
# Migration
# =============================================================================
