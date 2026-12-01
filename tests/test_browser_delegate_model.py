"""
Browser delegate (agency/tools/delegate.py) model/provider contract.

The Playwright sub-agent resolves its model through the router's DELEGATION
task type, which reads config.BROWSER_DELEGATION_MODEL. Per-provider request
shape differs in one place: Gemini gets no explicit temperature (Gemini 3
migration guidance in the google-gemini/cookbook), Claude keeps
DELEGATION_TEMPERATURE. Headless: the router is faked at its module binding
and ends the task with a report_result call, so the loop finishes in one round
without starting a browser. A text-only reply would not end it — that is
nudged now, and the loop's own behaviour is covered by
tests/test_delegate_loop.py.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

import config
from llm.router import LLMProvider, LLMResponse
from llm.types import ToolCall


class FakeRouter:
    def __init__(self):
        self.calls = []

    def chat(self, **kw):
        self.calls.append(kw)
        # Ends the task the way a real delegate does — by calling
        # report_result. A text-only reply would NOT end it: the loop nudges
        # that (agency/tools/delegate.py, MAX_IDLE_ROUNDS), so a fake that
        # only returned text would run three rounds and test the nudge
        # instead of the per-provider request shape this file is about.
        return LLMResponse(
            text="", success=True, provider=LLMProvider.ANTHROPIC,
            model="fake", tokens_in=1, tokens_out=1,
            tool_calls=[ToolCall(id="t1", name="report_result",
                                 input={"result": "done"})],
            raw_content=[])


@pytest.fixture
def delegate_env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BROWSER_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(config, "BROWSER_CREDENTIALS_PATH", tmp_path / "credentials.toml")
    router = FakeRouter()
    monkeypatch.setattr("llm.router.get_llm_router", lambda: router)
    return router


def _run(monkeypatch, router, model):
    from agency.tools.delegate import run_delegated_task
    monkeypatch.setattr(config, "BROWSER_DELEGATION_MODEL", model)
    out = run_delegated_task("Open https://example.com and report the title")
    assert out == "done"
    assert len(router.calls) == 1
    return router.calls[0]


def test_gemini_browser_delegate_sends_no_temperature(monkeypatch, delegate_env):
    call = _run(monkeypatch, delegate_env, "gemini-3.8-flash")
    assert call["temperature"] is None
    assert call["max_tokens"] == config.DELEGATION_MAX_TOKENS
    assert any(t["name"] == "report_result" for t in call["tools"])


def test_claude_browser_delegate_keeps_tuned_temperature(monkeypatch, delegate_env):
    call = _run(monkeypatch, delegate_env, "claude-haiku-4-5-20251001")
    assert call["temperature"] == config.DELEGATION_TEMPERATURE
