"""
Browser executor result contract: a page-carrying result also carries the
form it takes once superseded.

The delegate loop (agency/tools/delegate.py) reconstructs its transcript each
round and renders every page-carrying result but the newest in its
``condensed`` form. That only works if the executor supplies ``condensed``
for exactly the results that carry a page, and scrubs secrets from it the
way it scrubs the full content. These tests pin that boundary with the real
handlers over a fake page, so no browser starts.
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

from agency.tools.browser.tools import (
    BrowserToolExecutor,
    SUPERSEDED_PAGE_NOTE,
    get_browser_tool_definitions,
)


class _FakeResponse:
    status = 200


class _FakeLocator:
    """A locator over a page with one textbox and a body of text."""

    def __init__(self, present=True):
        self._present = present
        self.first = self

    async def aria_snapshot(self, **_kw):
        return '- textbox "Password" [ref=e6]: hunter2-SECRET\n- button "Go" [ref=e7]'

    async def inner_text(self):
        return "The body text.\n\n\n\nSecond paragraph."

    async def count(self):
        return 1 if self._present else 0

    async def fill(self, _text, **_kw):
        pass

    async def click(self, **_kw):
        pass


class _FakePage:
    url = "https://example.com/"

    async def goto(self, url, **_kw):
        self.url = url
        return _FakeResponse()

    async def title(self):
        return "Fixture"

    def locator(self, selector):
        # No <article>/<main>: read_text falls back to the body. Refs resolve.
        return _FakeLocator(present=selector in ("body",) or selector.startswith("aria-ref="))

    async def wait_for_load_state(self, *_a, **_kw):
        pass

    async def wait_for_timeout(self, _ms):
        pass


@pytest.fixture
def execute(tmp_path):
    (tmp_path / "credentials.toml").write_text(
        '[site]\nusername = "me"\npassword = "hunter2-SECRET"\n'
        'login_url = "https://example.com/login"\n'
    )
    loop = asyncio.new_event_loop()
    executor = BrowserToolExecutor(
        sessions_dir=tmp_path / "sessions",
        credentials_path=tmp_path / "credentials.toml",
        event_loop=loop,
    )
    page = _FakePage()

    async def _get_page():
        return page

    executor._engine.get_page = _get_page

    def _run(name, inp=None):
        return executor.execute(name, inp or {}, "t1")

    yield _run
    loop.close()


@pytest.mark.parametrize("name,inp", [
    ("navigate", {"url": "https://example.com"}),
    ("read_page", {}),
    ("click", {"ref": "e7"}),
    ("type", {"ref": "e6", "text": "hello"}),
    ("wait", {"seconds": 0.5}),
])
def test_page_carrying_results_supply_their_condensed_form(execute, name, inp):
    result = execute(name, inp)

    assert "[ref=e7]" in result["content"], "the full result carries the page"
    condensed = result["condensed"]
    assert "[ref=" not in condensed, "the condensed form drops the page"
    assert SUPERSEDED_PAGE_NOTE in condensed
    # The action line survives: it is the history the model keeps.
    assert condensed.split("\n")[0] == result["content"].split("\n")[0]


def test_read_text_carries_no_condensed_form(execute):
    """read_text output is the reading itself; it must survive later rounds."""
    result = execute("read_text")

    assert "condensed" not in result
    assert "The body text." in result["content"]
    assert "[ref=" not in result["content"]


def test_errors_carry_no_condensed_form(execute):
    result = execute("click", {"ref": "not-a-ref"})

    assert result["is_error"] is True
    assert "condensed" not in result


def test_credentials_carry_no_condensed_form(execute):
    result = execute("get_credentials", {"service": "site"})

    assert "condensed" not in result
    assert "hunter2-SECRET" in result["content"], "handed out once, unredacted"


def test_the_condensed_form_is_redacted_too(execute):
    """A type() action line echoes what was typed. Once the secret has been
    handed out, neither form of a later result may carry it."""
    execute("get_credentials", {"service": "site"})
    result = execute("type", {"ref": "e6", "text": "hunter2-SECRET"})

    assert "hunter2-SECRET" not in result["content"]
    assert "hunter2-SECRET" not in result["condensed"]
    assert "[redacted]" in result["condensed"]


def test_read_text_is_a_registered_tool():
    names = [t["name"] for t in get_browser_tool_definitions()]
    assert "read_text" in names
    assert "read_page" in names
