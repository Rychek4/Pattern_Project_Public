"""
Shared test infrastructure.

Design constraints:
- The pre-existing suites install bare ModuleType stubs for ``core`` /
  ``core.logger`` / ``dotenv`` at *import* (collection) time and rely on
  them; other suites evict those stubs with hand-rolled loops. This
  conftest must not fight either behavior, so stub eviction stays opt-in
  via ``evict_core_stubs()`` (new test modules call it at the top, same
  contract as the existing eviction loops).
- ``config.DATABASE_PATH`` and the ``core.database`` singleton are
  restored around every test so DB-touching tests can't leak state into
  each other (previously leaked by several suites).

Fixture idiom (proven in test_memory_dedup.py / test_derivation_trace.py):
real temp SQLite with the full schema via init_database(), embeddings
faked as unit vectors at controlled angles, LLM never called.
"""

import math
import os
import sys
from pathlib import Path

# Fictional identities for the whole suite, set before config is first
# imported. Nothing in the code may assume these particular names.
os.environ.setdefault("USER_NAME", "Alex")
os.environ.setdefault("AI_NAME", "Nova")
os.environ.setdefault("ADMIN_USERNAME", "alex")

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def evict_core_stubs():
    """Drop bare ModuleType stubs left in sys.modules by earlier suites.

    Call at the top of any test module that needs the real ``core`` /
    ``config`` packages. Detects stubs by the absence of ``__file__``,
    same heuristic the existing suites use.
    """
    for mod in ("core", "core.logger", "dotenv"):
        m = sys.modules.get(mod)
        if m is not None and not hasattr(m, "__file__"):
            del sys.modules[mod]


def _real_module(name):
    m = sys.modules.get(name)
    return m if (m is not None and hasattr(m, "__file__")) else None


@pytest.fixture(autouse=True)
def _restore_db_globals():
    """Snapshot/restore config.DATABASE_PATH and the core.database singleton.

    Guarded lookups: during the LLM-unit suites ``core`` may be a bare
    stub, and ``config`` may not be imported at all — touch nothing in
    those cases.
    """
    cfg = _real_module("config")
    dbmod = _real_module("core.database")
    saved_path = getattr(cfg, "DATABASE_PATH", None) if cfg else None
    saved_db = getattr(dbmod, "_db", None) if dbmod else None
    yield
    if cfg is not None and saved_path is not None:
        cfg.DATABASE_PATH = saved_path
    dbmod = _real_module("core.database")
    if dbmod is not None:
        dbmod._db = saved_db


# ---------------------------------------------------------------------------
# Embedding fakes: unit vectors at controlled angles, cosine sims are exact.
# ---------------------------------------------------------------------------

EMBED_DIM = 8


def vec_at(angle_cos: float, dim: int = EMBED_DIM) -> np.ndarray:
    """Unit vector whose cosine similarity to vec_at(1.0) is angle_cos."""
    theta = math.acos(max(-1.0, min(1.0, angle_cos)))
    v = np.zeros(dim, dtype=np.float32)
    v[0] = math.cos(theta)
    v[1] = math.sin(theta)
    return v


class EmbeddingRegistry(dict):
    """text -> vector registry; unregistered text gets a stable orthogonal-ish
    fallback so lookups never KeyError in incidental code paths."""

    def lookup(self, text):
        if text in self:
            return self[text]
        v = np.zeros(EMBED_DIM, dtype=np.float32)
        v[2 + (hash(text) % (EMBED_DIM - 2))] = 1.0
        return v


@pytest.fixture
def embed_registry():
    return EmbeddingRegistry()


@pytest.fixture
def fresh_db(tmp_path):
    """Full-schema temp database; returns the Database instance.

    Sets config.DATABASE_PATH to the temp file for code that re-derives
    the path from config (restored by _restore_db_globals).
    """
    evict_core_stubs()
    import config
    from core.database import init_database

    db_path = tmp_path / "test.db"
    config.DATABASE_PATH = db_path
    db = init_database(db_path)
    seed_test_users(db)
    return db


def seed_test_users(db):
    """Two ordinary accounts for tests: 'alex' (the admin) and 'jordan'.

    The schema itself seeds only 'unknown'; real installs create their own
    accounts. Passwords stay NULL, as on an install before login is set up.
    """
    db.execute(
        "INSERT OR IGNORE INTO users (username, display_name, password_hash, can_use_tools) "
        "VALUES ('alex', 'Alex', NULL, 1), ('jordan', 'Jordan', NULL, 1)"
    )


@pytest.fixture
def fake_embeddings(monkeypatch, embed_registry):
    """Patch the embedding layer everywhere the memory pipeline binds it.

    Returns the registry; tests register text -> vec_at(...) entries.
    """
    evict_core_stubs()

    def fake_get_embedding(text):
        return embed_registry.lookup(text)

    def fake_batch(query, matrix):
        if len(matrix) == 0:
            return np.array([])
        q = np.asarray(query, dtype=np.float32)
        m = np.asarray(matrix, dtype=np.float32)
        qn = q / (np.linalg.norm(q) or 1.0)
        norms = np.linalg.norm(m, axis=1)
        norms[norms == 0] = 1.0
        return (m / norms[:, None]) @ qn

    for target in (
        "memory.vector_store.get_embedding",
        "memory.narrative_store.get_embedding",
        "core.embeddings.get_embedding",
    ):
        try:
            monkeypatch.setattr(target, fake_get_embedding)
        except (AttributeError, ModuleNotFoundError):
            pass
    for target in (
        "memory.vector_store.is_model_loaded",
        "memory.narrative_store.is_model_loaded",
        "core.embeddings.is_model_loaded",
    ):
        try:
            monkeypatch.setattr(target, lambda: True)
        except (AttributeError, ModuleNotFoundError):
            pass
    try:
        monkeypatch.setattr("core.embeddings.cosine_similarity_batch", fake_batch)
    except (AttributeError, ModuleNotFoundError):
        pass
    return embed_registry


class MockRouter:
    """Scripted LLM router. Set .responses (list, popped FIFO) or .reply.

    Records every generate() call in .calls for assertions.
    """

    def __init__(self):
        self.calls = []
        self.responses = []
        self.reply = ""

    def _next_text(self):
        if self.responses:
            return self.responses.pop(0)
        return self.reply

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        text = self._next_text()

        class _Resp:
            success = True
            content = text
            error = None
            model = kwargs.get("model", "mock-model")

        return _Resp()


@pytest.fixture
def mock_router(monkeypatch):
    router = MockRouter()
    try:
        monkeypatch.setattr("llm.router.get_llm_router", lambda: router)
    except (AttributeError, ModuleNotFoundError):
        pass
    return router
