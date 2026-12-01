"""
Tests for the admin-only raw-read surfaces (interface/web_server.py).

The household privacy model keeps whisper-derived memories unscoped in
storage — Nova's judgment is the boundary. That only holds if surfaces
that read memories/prompts straight from the database (dev tools, the
memory search API) are operator-only. These tests pin the path classifier
and the middleware's 403 behavior for authenticated non-admins.

Fully offline: the middleware is exercised through a scratch FastAPI app
with TestClient — no engine, no database writes, no network.

Run: python -m pytest tests/test_admin_only_paths.py
"""

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

pytest.importorskip("fastapi")

from interface import web_server
from interface.web_server import (
    AUTH_COOKIE_NAME,
    AuthMiddleware,
    _create_session_token,
    _is_admin_only_path,
)


# ---------------------------------------------------------------------------
# Path classifier
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "/dev",
    "/dev/memory",
    "/dev/prompt",
    "/api/dev/memory-eval",
    "/api/dev/seams/run",
    "/api/dev/memory-walk/simulate",
    "/dev/memory-walk",
    "/api/memories/search",
    "/api/admin/directive",
    "/api/admin/last-prompt",
])
def test_admin_only_paths_match(path):
    assert _is_admin_only_path(path)


@pytest.mark.parametrize("path", [
    "/",
    "/api/stats",
    "/api/users/presence",
    "/api/upload",
    "/device",          # prefix must not over-match "/dev"
    "/development",
    "/api/device/foo",
    "/auth/login",
])
def test_public_paths_do_not_match(path):
    assert not _is_admin_only_path(path)


# ---------------------------------------------------------------------------
# Middleware behavior
# ---------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(web_server, "_auth_required", lambda: True)

    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/api/memories/search")
    @app.get("/dev/memory")
    @app.get("/api/stats")
    async def ok():
        return {"ok": True}

    return TestClient(app)


def _login_cookie(username):
    return {AUTH_COOKIE_NAME: _create_session_token(username)}


def test_unauthenticated_gets_401(client):
    resp = client.get("/api/memories/search")
    assert resp.status_code == 401


def test_non_admin_blocked_from_raw_memory_reads(client):
    cookies = _login_cookie("jordan")
    assert client.get("/api/memories/search", cookies=cookies).status_code == 403
    assert client.get("/dev/memory", cookies=cookies).status_code == 403


def test_non_admin_allowed_on_normal_api(client):
    resp = client.get("/api/stats", cookies=_login_cookie("jordan"))
    assert resp.status_code == 200


def test_admin_allowed_on_raw_memory_reads(client):
    resp = client.get("/api/memories/search", cookies=_login_cookie("alex"))
    assert resp.status_code == 200
