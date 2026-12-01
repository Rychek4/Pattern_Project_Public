"""
Tests for /voice/* auth (voice/auth.py): per-device tokens plus the
web-session alternative used by the phone client.

Fully offline: token parsing is pure env-var string handling, and the FastAPI
dependency is exercised through a scratch router with TestClient — no Gemini,
no network, no database.

Run: python -m pytest tests/test_voice_auth.py
"""

import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Prefer the REAL core.logger (other suites in this run need the real core
# package — a global stub poisons their lazy imports). Stub it only when it
# genuinely can't load (e.g. rich not installed in a minimal environment).
try:
    import core.logger  # noqa: F401
except Exception:
    if "core" not in sys.modules:
        sys.modules["core"] = types.ModuleType("core")
    _log = types.ModuleType("core.logger")
    _noop = lambda *a, **k: None  # noqa: E731
    for _name in ("log_info", "log_warning", "log_error", "log_success"):
        setattr(_log, _name, _noop)
    # PEP 562 fallback: any other log_* helper resolves to a no-op, so the
    # stub keeps up as modules deeper in the import graph want more names.
    _log.__getattr__ = lambda name: _noop
    sys.modules["core.logger"] = _log

# config.py calls `from dotenv import load_dotenv` at import time; stub dotenv
# if python-dotenv isn't installed so the REAL config module still loads (other
# tests in the suite rely on the real one — don't replace sys.modules["config"]).
try:
    import dotenv  # noqa: F401
except ImportError:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = _dotenv

import config as _config  # noqa: E402
from voice import auth  # noqa: E402


def _load(tokens_value: str):
    _config.VOICE_API_TOKENS = tokens_value
    return auth.load_voice_tokens()


# --- load_voice_tokens parsing ---------------------------------------------

def test_empty_env_fails_closed():
    assert _load("") == {}
    assert auth.get_device_count() == 0


def test_whitespace_only_fails_closed():
    assert _load("   ") == {}


def test_single_entry():
    assert _load("kitchen:tk_abc") == {"tk_abc": "kitchen"}


def test_multiple_entries():
    tokens = _load("kitchen:tk_a,office:tk_b")
    assert tokens == {"tk_a": "kitchen", "tk_b": "office"}
    assert auth.get_device_count() == 2


def test_whitespace_around_entries_is_stripped():
    tokens = _load(" kitchen : tk_a , office : tk_b ")
    assert tokens == {"tk_a": "kitchen", "tk_b": "office"}


def test_malformed_entries_are_skipped():
    tokens = _load("kitchen:tk_a,justalabel,:tk_orphan,nolabel:,office:tk_b")
    assert tokens == {"tk_a": "kitchen", "tk_b": "office"}


def test_trailing_comma_is_harmless():
    assert _load("kitchen:tk_a,") == {"tk_a": "kitchen"}


def test_token_containing_colon_keeps_full_token():
    # partition() splits on the FIRST colon; the rest belongs to the token.
    assert _load("dev:tk_a:b") == {"tk_a:b": "dev"}


def test_reload_replaces_previous_tokens():
    _load("kitchen:tk_a")
    tokens = _load("office:tk_b")
    assert tokens == {"tk_b": "office"}
    assert "tk_a" not in tokens


def test_duplicate_token_last_label_wins():
    tokens = _load("kitchen:tk_a,office:tk_a")
    assert tokens == {"tk_a": "office"}


# --- require_voice_auth dependency -------------------------------------------

def _make_client():
    from fastapi import APIRouter, Depends, FastAPI, Request
    from fastapi.testclient import TestClient

    router = APIRouter(dependencies=[Depends(auth.require_voice_auth)])

    @router.get("/probe")
    async def probe(request: Request):
        return {
            "device": request.state.voice_device,
            "user": getattr(request.state, "voice_user", None),
        }

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_session_validator():
    """Each test starts with no web-session validator registered."""
    auth.set_session_validator(None)
    yield
    auth.set_session_validator(None)


def test_valid_token_passes_and_sets_device_label():
    _load("kitchen:tk_valid")
    client = _make_client()
    resp = client.get("/probe", headers={"X-Voice-Token": "tk_valid"})
    assert resp.status_code == 200
    assert resp.json() == {"device": "kitchen", "user": None}


def test_missing_header_is_401():
    _load("kitchen:tk_valid")
    client = _make_client()
    assert client.get("/probe").status_code == 401


def test_wrong_token_is_401():
    _load("kitchen:tk_valid")
    client = _make_client()
    resp = client.get("/probe", headers={"X-Voice-Token": "tk_wrong"})
    assert resp.status_code == 401


def test_empty_allowlist_rejects_everything():
    _load("")
    client = _make_client()
    resp = client.get("/probe", headers={"X-Voice-Token": "tk_anything"})
    assert resp.status_code == 401


# --- session-cookie alternative (the web client path) -------------------------

def _cookie_validator(request):
    """Stand-in for web_server's validator: accept session cookie 'good'."""
    return "alex" if request.cookies.get("pattern_session") == "good" else None


def test_valid_session_passes_without_token():
    _load("")
    auth.set_session_validator(_cookie_validator)
    client = _make_client()
    resp = client.get("/probe", cookies={"pattern_session": "good"})
    assert resp.status_code == 200
    # Label becomes the username, and voice_user is set for attribution.
    assert resp.json() == {"device": "alex", "user": "alex"}


def test_invalid_session_and_no_token_is_401():
    _load("")
    auth.set_session_validator(_cookie_validator)
    client = _make_client()
    resp = client.get("/probe", cookies={"pattern_session": "expired"})
    assert resp.status_code == 401


def test_neither_token_nor_session_is_401():
    _load("kitchen:tk_valid")
    auth.set_session_validator(_cookie_validator)
    client = _make_client()
    assert client.get("/probe").status_code == 401


def test_token_wins_over_session_and_does_not_set_user():
    # A device request that happens to carry a cookie stays a device request.
    _load("kitchen:tk_valid")
    auth.set_session_validator(_cookie_validator)
    client = _make_client()
    resp = client.get(
        "/probe",
        headers={"X-Voice-Token": "tk_valid"},
        cookies={"pattern_session": "good"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"device": "kitchen", "user": None}


def test_bad_token_falls_back_to_valid_session():
    _load("kitchen:tk_valid")
    auth.set_session_validator(_cookie_validator)
    client = _make_client()
    resp = client.get(
        "/probe",
        headers={"X-Voice-Token": "tk_wrong"},
        cookies={"pattern_session": "good"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"device": "alex", "user": "alex"}


def test_crashing_validator_fails_closed():
    _load("")

    def boom(request):
        raise RuntimeError("validator exploded")

    auth.set_session_validator(boom)
    client = _make_client()
    resp = client.get("/probe", cookies={"pattern_session": "good"})
    assert resp.status_code == 401
