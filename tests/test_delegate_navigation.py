"""
What a blocked page tells the delegate about its next move.

A search-heavy delegation lives or dies on not wasting rounds. Observed live
2026-09-06: 8 of 15 rounds went on DuckDuckGo's main, HTML and Lite endpoints,
all answering HTTP 418, and the run ended mid-extraction on the source that
did work. The status was in the result the whole time — as a bare number, with
nothing saying what it meant.

The handler is exercised against a fake page, so these run with no browser and
no network while still going through the real navigate path.
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

from agency.tools.browser.tools import BrowserToolExecutor, status_guidance


# ---------------------------------------------------------------------------
# The mapping
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", [401, 403, 405, 418, 429, 451, 503])
def test_a_refusal_says_stop_trying_this_host(status):
    guidance = status_guidance(status)
    assert str(status) in guidance
    assert "refused automated access" in guidance
    assert "different source" in guidance


def test_a_missing_page_is_not_a_refusal():
    """404 means find the right address — not abandon the host."""
    guidance = status_guidance(404)
    assert "nothing exists at this URL" in guidance
    assert "refused automated access" not in guidance


def test_other_errors_warn_without_prescribing():
    guidance = status_guidance(500)
    assert "500" in guidance
    assert "error page" in guidance


@pytest.mark.parametrize("status", [200, 204, 301, 302, 399, "unknown", None])
def test_a_working_page_gets_no_note(status):
    assert status_guidance(status) == ""


# ---------------------------------------------------------------------------
# The wiring: guidance must reach the delegate, above the page
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, status):
        self.status = status


class _FakeLocator:
    async def aria_snapshot(self, **_kw):
        return '- generic [ref=e1]:\n  - text: blocked'


class _FakePage:
    """Just enough page for navigate() and read_page() to run."""

    def __init__(self, status):
        self._status = status
        self.url = "https://duckduckgo.com/"

    async def goto(self, url, **_kw):
        self.url = url
        return _FakeResponse(self._status)

    async def title(self):
        return "Anomaly"

    def locator(self, _selector):
        return _FakeLocator()


@pytest.fixture
def navigate(tmp_path):
    """Run the real navigate handler against a page returning `status`."""
    (tmp_path / "credentials.toml").write_text("")
    loop = asyncio.new_event_loop()
    executor = BrowserToolExecutor(
        sessions_dir=tmp_path / "sessions",
        credentials_path=tmp_path / "credentials.toml",
        event_loop=loop,
    )

    def _go(url, status):
        page = _FakePage(status)

        async def _get_page():
            return page

        executor._engine.get_page = _get_page
        return executor.execute("navigate", {"url": url}, "t1")["content"]

    yield _go
    loop.close()


def test_the_delegate_is_told_the_host_refused_it(navigate):
    content = navigate("https://duckduckgo.com", 418)

    assert "HTTP 418" in content
    assert "refused automated access" in content
    # Above the page, not buried under a snapshot that may be truncated.
    assert content.index("refused automated access") < content.index("[ref=e1]")


def test_a_normal_page_carries_no_note(navigate):
    content = navigate("https://example.com", 200)

    assert "HTTP 200" in content
    assert "NOTE:" not in content
