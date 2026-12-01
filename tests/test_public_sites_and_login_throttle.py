"""
The published blog and Dispatch are served by the app, publicly, from their
built folders; login attempts are throttled per client address; a running
server can be asked to stop through a file.

Pure helpers only: no engine, no database, no network.
"""

import collections
import time
import types

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

from interface import web_server as ws  # noqa: E402


# ── Public site paths ───────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/blog", "/blog/", "/blog/post/index.html",
                                  "/dispatch", "/dispatch/feed.xml"])
def test_published_sites_are_public(path):
    assert ws._is_public_site_path(path)


@pytest.mark.parametrize("path", ["/blog/write", "/blog/write/", "/api/blog/posts",
                                  "/blogger", "/dispatcher", "/"])
def test_write_page_and_lookalikes_are_not_public(path):
    assert not ws._is_public_site_path(path)


def test_static_site_file_serves_files_and_directory_indexes(tmp_path):
    (tmp_path / "index.html").write_text("home", encoding="utf-8")
    (tmp_path / "post").mkdir()
    (tmp_path / "post" / "index.html").write_text("post", encoding="utf-8")
    (tmp_path / "style.css").write_text("css", encoding="utf-8")

    assert ws._static_site_file(str(tmp_path), "").name == "index.html"
    assert ws._static_site_file(str(tmp_path), "post").read_text(encoding="utf-8") == "post"
    assert ws._static_site_file(str(tmp_path), "post/").read_text(encoding="utf-8") == "post"
    assert ws._static_site_file(str(tmp_path), "style.css").name == "style.css"
    assert ws._static_site_file(str(tmp_path), "missing.html") is None


def test_static_site_file_refuses_paths_outside_the_folder(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (tmp_path / "secret.txt").write_text("no", encoding="utf-8")
    assert ws._static_site_file(str(site), "../secret.txt") is None
    assert ws._static_site_file(str(site), "a/../../secret.txt") is None
    assert ws._static_site_file("", "index.html") is None


# ── Login throttle ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_login_failures():
    ws._login_failures.clear()
    yield
    ws._login_failures.clear()


def test_login_blocks_after_too_many_failures_and_names_the_wait():
    for _ in range(ws._LOGIN_MAX_FAILURES - 1):
        ws._record_login_failure("203.0.113.5")
    assert ws._login_blocked_for("203.0.113.5") == 0
    ws._record_login_failure("203.0.113.5")
    wait = ws._login_blocked_for("203.0.113.5")
    assert 0 < wait <= ws._LOGIN_WINDOW_SECONDS
    # Another address is unaffected.
    assert ws._login_blocked_for("203.0.113.6") == 0


def test_old_failures_age_out_of_the_window():
    stale = time.time() - ws._LOGIN_WINDOW_SECONDS - 5
    ws._login_failures["203.0.113.7"] = collections.deque(
        [stale] * ws._LOGIN_MAX_FAILURES)
    assert ws._login_blocked_for("203.0.113.7") == 0
    assert "203.0.113.7" not in ws._login_failures


def test_client_address_trusts_the_proxy_header_only_from_loopback():
    def req(host, real_ip=None):
        headers = {"x-real-ip": real_ip} if real_ip else {}
        return types.SimpleNamespace(client=types.SimpleNamespace(host=host),
                                     headers=headers)

    assert ws._client_address(req("127.0.0.1", "198.51.100.9")) == "198.51.100.9"
    assert ws._client_address(req("127.0.0.1")) == "127.0.0.1"
    # A remote client cannot choose its own bucket by sending the header.
    assert ws._client_address(req("198.51.100.20", "10.0.0.1")) == "198.51.100.20"


# ── Model dropdown ──────────────────────────────────────────────────────────

def test_gemini_models_are_offered_only_when_a_gemini_key_is_set(monkeypatch):
    import config
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    offered = [m["id"] for m in ws.selectable_models()]
    assert offered and not any(i.startswith("gemini-") for i in offered)
    assert any(i.startswith("claude-") for i in offered)

    monkeypatch.setattr(config, "GEMINI_API_KEY", "a-key")
    assert [m["id"] for m in ws.selectable_models()] == [m["id"] for m in config.SELECTABLE_MODELS]


def test_conversation_model_default_comes_from_config(monkeypatch):
    import sys
    import config
    # Other suites leave a bare stand-in for this module in sys.modules;
    # drop it for this test so the real one is imported (restored after).
    stub = sys.modules.get("core.user_settings")
    if stub is not None and not hasattr(stub, "__file__"):
        monkeypatch.delitem(sys.modules, "core.user_settings")
    from core.user_settings import UserSettings
    assert UserSettings().conversation_model == config.ANTHROPIC_MODEL_CONVERSATION
