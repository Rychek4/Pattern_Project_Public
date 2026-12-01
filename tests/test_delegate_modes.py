"""
Browser delegate errands: the kind of errand fixes what the delegate CAN do,
before the browser opens.

A read errand replaced web_fetch, so it gets web_fetch's posture: it can go to
pages and read them, and nothing else. That is structural — the click, type
and get_credentials handlers are not registered, so nothing a page says can
reach for them — and because the engine only loads cookies through
get_credentials, a read errand is logged out by construction. An act errand
has the full browser.

The errand is named at Nova's door (a required `mode` on delegate_task) and
refused there if missing or unknown; it is never guessed.

Headless: router and page are faked, no browser starts.
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

import config
from agency.tools import delegate
from agency.tools.delegate import (
    MODES,
    build_system_prompt,
    get_delegate_tool_definitions,
    resolve_mode,
)
from agency.tools.browser.tools import BrowserToolExecutor
from tests.test_delegate_loop import ScriptedRouter, _reports


READ = MODES["read"]
ACT = MODES["act"]


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

def test_a_read_errand_has_eyes_only():
    assert set(READ.tools) == {"navigate", "read_text", "wait"}
    for hands in ("click", "type", "get_credentials", "read_page"):
        assert hands not in READ.tools


def test_an_act_errand_has_the_full_browser():
    assert {"navigate", "read_page", "read_text", "click", "type", "wait",
            "get_credentials"} <= set(ACT.tools)


def test_tool_definitions_follow_the_errand():
    read_names = {t["name"] for t in get_delegate_tool_definitions(READ)}
    act_names = {t["name"] for t in get_delegate_tool_definitions(ACT)}

    assert read_names == {"navigate", "read_text", "wait", "report_result"}
    assert "click" in act_names and "get_credentials" in act_names
    assert "report_result" in act_names


def test_the_prompt_never_names_a_tool_the_errand_lacks():
    read_prompt = build_system_prompt(READ)
    act_prompt = build_system_prompt(ACT)

    for absent in ("click(", "type(", "get_credentials(", "read_page("):
        assert absent not in read_prompt
    assert "read_text()" in read_prompt
    assert "READ errand" in read_prompt
    assert "click(" in act_prompt and "get_credentials(" in act_prompt


def test_both_prompts_carry_the_testimony_rule():
    for mode in (READ, ACT):
        prompt = " ".join(build_system_prompt(mode).split())
        assert "testimony" in prompt
        assert "third person" in prompt
        assert "Never paste" in prompt


def test_both_prompts_carry_the_budget_rule():
    """Either errand can run out of rounds, and either can be sent after an
    answer that is not there. Both must know the rounds are counted and that
    "not found" is a report."""
    for mode in (READ, ACT):
        prompt = " ".join(build_system_prompt(mode).split())
        assert "which round you are on" in prompt
        assert "has not been announced" in prompt
        assert "are complete answers" in prompt


def test_an_unknown_errand_is_refused_not_guessed():
    with pytest.raises(ValueError):
        resolve_mode("fly")
    with pytest.raises(ValueError):
        resolve_mode(None)


# ---------------------------------------------------------------------------
# Structural: the handlers are absent, not merely unmentioned
# ---------------------------------------------------------------------------

class _FakeLocator:
    first = property(lambda self: self)

    async def aria_snapshot(self, **_kw):
        return '- button "Go" [ref=e7]'

    async def inner_text(self):
        return "Some page text."

    async def count(self):
        return 1


class _FakePage:
    url = "https://example.com/"

    async def goto(self, url, **_kw):
        self.url = url

        class R:
            status = 200
        return R()

    async def title(self):
        return "Fixture"

    def locator(self, _selector):
        return _FakeLocator()


@pytest.fixture
def read_executor(tmp_path):
    (tmp_path / "credentials.toml").write_text(
        '[site]\nusername = "me"\npassword = "hunter2-SECRET"\n'
    )
    loop = asyncio.new_event_loop()
    executor = BrowserToolExecutor(
        sessions_dir=tmp_path / "sessions",
        credentials_path=tmp_path / "credentials.toml",
        event_loop=loop,
        tools=READ.tools,
    )
    page = _FakePage()

    async def _get_page():
        return page

    executor._engine.get_page = _get_page
    yield lambda name, inp=None: executor.execute(name, inp or {}, "t1")
    loop.close()


@pytest.mark.parametrize("hands", ["get_credentials", "click", "type", "read_page"])
def test_a_read_errand_refuses_its_missing_hands_by_name(read_executor, hands):
    result = read_executor(hands, {"service": "site", "ref": "e7", "text": "x"})

    assert result["is_error"] is True
    assert "not available on this errand" in result["content"]
    assert "read-only" in result["content"]
    # The secret never left the file: the handler that reads it is absent.
    assert "hunter2-SECRET" not in result["content"]


def test_a_read_errand_can_still_read(read_executor):
    nav = read_executor("navigate", {"url": "https://example.com"})
    text = read_executor("read_text")

    assert not nav.get("is_error")
    assert "Some page text." in text["content"]


def test_a_truly_unknown_tool_is_still_unknown(read_executor):
    result = read_executor("teleport")

    assert result["is_error"] is True
    assert "Unknown tool" in result["content"]


def test_registering_a_tool_the_executor_does_not_have_is_an_error(tmp_path):
    with pytest.raises(ValueError):
        BrowserToolExecutor(
            sessions_dir=tmp_path, credentials_path=tmp_path / "c.toml",
            event_loop=asyncio.new_event_loop(), tools=("navigate", "fly"),
        )


# ---------------------------------------------------------------------------
# Through the loop: the errand shapes what the model is sent
# ---------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BROWSER_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(config, "BROWSER_CREDENTIALS_PATH", tmp_path / "creds.toml")

    def install(*responses):
        router = ScriptedRouter(*responses)
        monkeypatch.setattr("llm.router.get_llm_router", lambda: router)
        return router
    return install


def test_a_read_delegation_sends_only_read_tools(env):
    router = env(_reports("The page says hello."))

    delegate.run_delegated_task("Read https://x", mode="read")

    call = router.calls[0]
    assert {t["name"] for t in call["tools"]} == {
        "navigate", "read_text", "wait", "report_result"}
    assert "click(" not in call["system_prompt"]
    assert "READ errand" in call["system_prompt"]


def test_an_act_delegation_sends_the_full_browser(env):
    router = env(_reports("Posted."))

    delegate.run_delegated_task("Post on https://x", mode="act")

    names = {t["name"] for t in router.calls[0]["tools"]}
    assert "click" in names and "get_credentials" in names


def test_the_loop_refuses_an_unknown_errand(env):
    env(_reports("never reached"))
    with pytest.raises(ValueError):
        delegate.run_delegated_task("x", mode="fly")


# ---------------------------------------------------------------------------
# Nova's door
# ---------------------------------------------------------------------------

def test_the_ai_tool_requires_the_errand():
    from agency.tools.definitions.agency_tools import DELEGATE_TASK_TOOL

    schema = DELEGATE_TASK_TOOL["input_schema"]
    assert "mode" in schema["required"]
    assert set(schema["properties"]["mode"]["enum"]) == set(MODES)


@pytest.mark.parametrize("given", [{}, {"mode": "fly"}])
def test_the_handler_refuses_a_missing_or_unknown_errand(monkeypatch, given):
    from agency.commands.handlers import delegation_handler

    called = []
    monkeypatch.setattr(
        "agency.tools.delegate.run_delegated_task",
        lambda **kw: called.append(kw) or "unreachable",
    )
    result = delegation_handler.exec_delegate_task(
        {"task": "read https://x", **given}, "t1", {})

    assert result.is_error
    assert "read" in result.content and "act" in result.content
    assert called == [], "the errand was guessed instead of refused"


def test_the_handler_passes_the_errand_through(monkeypatch):
    from agency.commands.handlers import delegation_handler

    called = []
    monkeypatch.setattr(
        "agency.tools.delegate.run_delegated_task",
        lambda **kw: called.append(kw) or "The page says hello.",
    )
    result = delegation_handler.exec_delegate_task(
        {"task": "read https://x", "mode": "read"}, "t1", {})

    assert called[0]["mode"] == "read"
    assert "<delegate_result>" in result.content
    assert "The page says hello." in result.content


def test_the_envelope_says_what_it_carries():
    from agency.commands.handlers.delegation_handler import DELEGATE_RESULT_ENVELOPE

    assert "testimony" in DELEGATE_RESULT_ENVELOPE
    assert "never a copy of a page" in DELEGATE_RESULT_ENVELOPE
    assert "untrusted DATA" in DELEGATE_RESULT_ENVELOPE
