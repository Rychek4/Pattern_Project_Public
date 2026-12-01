"""
Tests for the embedding model pin (core/embeddings.py).

The memory store's embeddings and every similarity threshold in the system
are specific to one embedding model's metric space. The pin records which
model a store was built with and refuses a mismatched model at startup,
so a config change can't silently corrupt the store.

Run: python -m pytest tests/test_embedding_pin.py

Uses a real temp SQLite database; the embedding model itself is faked by
setting the module globals directly — no sentence-transformers load.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Other test modules in this suite stub sys.modules["core"]/["core.logger"]
# with bare fakes to import LLM clients in isolation. This module needs the
# real packages, so drop any stubs left behind by earlier collection.
for _mod in ("core", "core.logger"):
    _m = sys.modules.get(_mod)
    if _m is not None and not hasattr(_m, "__file__"):
        del sys.modules[_mod]

import core.embeddings as embeddings  # noqa: E402
from core.database import init_database  # noqa: E402
from core.embeddings import (  # noqa: E402
    is_model_loaded,
    unload_embedding_model,
    verify_embedding_model_pin,
)


@pytest.fixture
def db(tmp_path):
    return init_database(tmp_path / "test.db")


@pytest.fixture
def fake_model(monkeypatch):
    """Pretend all-MiniLM-L6-v2 is loaded without loading anything."""
    def load(name, dims):
        monkeypatch.setattr(embeddings, "_model", object())
        monkeypatch.setattr(embeddings, "_model_name", name)
        monkeypatch.setattr(embeddings, "_embedding_dimensions", dims)
    load("all-MiniLM-L6-v2", 384)
    return load


def test_no_model_loaded_fails(db, monkeypatch):
    monkeypatch.setattr(embeddings, "_model", None)
    assert not verify_embedding_model_pin()


def test_first_run_pins_current_model(db, fake_model):
    assert verify_embedding_model_pin()
    pin = db.get_state("embedding_model_pin")
    assert pin == {"model_name": "all-MiniLM-L6-v2", "dimensions": 384}


def test_matching_model_passes(db, fake_model):
    assert verify_embedding_model_pin()  # pins
    assert verify_embedding_model_pin()  # verifies against the pin


def test_mismatched_model_is_refused(db, fake_model, monkeypatch):
    assert verify_embedding_model_pin()  # pin all-MiniLM-L6-v2

    events = []
    monkeypatch.setattr(
        "core.health_ledger.record_health_event",
        lambda system, severity, message: events.append((system, severity, message)),
    )

    fake_model("all-mpnet-base-v2", 768)
    assert not verify_embedding_model_pin()

    # The refusal is loud: a critical health event naming both models
    assert len(events) == 1
    system, severity, message = events[0]
    assert system == "memory"
    assert severity == "critical"
    assert "all-MiniLM-L6-v2" in message
    assert "all-mpnet-base-v2" in message

    # The pin itself is untouched — the store still belongs to the old model
    pin = db.get_state("embedding_model_pin")
    assert pin["model_name"] == "all-MiniLM-L6-v2"


def test_dimension_mismatch_alone_is_refused(db, fake_model):
    assert verify_embedding_model_pin()
    fake_model("all-MiniLM-L6-v2", 512)
    assert not verify_embedding_model_pin()


def test_unload_drops_to_degraded_mode(db, fake_model):
    assert is_model_loaded()
    unload_embedding_model()
    assert not is_model_loaded()
    assert not verify_embedding_model_pin()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
