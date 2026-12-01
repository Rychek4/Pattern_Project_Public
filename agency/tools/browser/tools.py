"""
Pattern Project - Browser Tool Definitions and Executor

Defines the 7 browser tools available to the delegate sub-agent and provides
the BrowserToolExecutor that runs them.

Tools:
    navigate(url)              - Go to a URL
    read_page()                - Re-read the current page (snapshot, for acting)
    read_text()                - The page's main content as text (for reading)
    click(ref)                 - Click the element a snapshot ref points at
    type(ref, text)            - Type into the element a snapshot ref points at
    wait(seconds)              - Wait for dynamic content to load
    get_credentials(service)   - Read-only credential lookup

The invariant that makes this small: EVERY page-changing tool result ends
with the page it produced (see ``_with_page``). The delegate therefore always
holds a current snapshot and always acts on refs from its most recent tool
result, so refs cannot go stale between reading and acting, and the model
does not need a read_page() round after every action. read_page() remains
for re-reading a page that changed on its own (a late render, a redirect).

The contract with the loop (agency/tools/delegate.py): ``execute`` returns a
dict with ``tool_use_id`` and ``content``, plus ``is_error`` when the tool
failed and ``condensed`` when the result carries a page. ``condensed`` is
what the result should read as once a LATER result has superseded it — the
action line kept, the snapshot dropped. Only the newest page is ground
truth (its refs are the only valid ones), so the loop renders every earlier
page-carrying result in its condensed form rather than re-sending a stale
12k-char tree every round for the rest of the delegation. A result without
``condensed`` (read_text, credentials, errors) is kept verbatim: the model
may still need it.

The executor holds a reference to the BrowserEngine and manages the
async-to-sync bridge needed by the delegate's tool loop.
"""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

from core.logger import log_warning, log_error

from agency.tools.browser.page_reader import (
    BrowserToolError,
    assert_present,
    locate_ref,
    read_page,
    read_text,
)


@dataclass(frozen=True)
class PageResult:
    """A tool outcome that carries the page it produced.

    ``action`` is what happened ("Clicked e11", "Navigated to ... (HTTP 200)"
    plus any status guidance); ``page`` is the snapshot afterwards. They are
    kept apart so ``execute`` can render both forms the loop needs: the full
    result for the round it was produced in, and the condensed form (action
    only) once a later result has superseded it.
    """
    action: str
    page: str


# What a superseded page-carrying result reads as. Says why the page is gone
# so the model does not go looking for refs in it.
SUPERSEDED_PAGE_NOTE = (
    "[page snapshot omitted — superseded by a later result; its refs are no "
    "longer valid]"
)


# =============================================================================
# TOOL DEFINITIONS (Anthropic-shaped; the router translates them for Gemini)
# =============================================================================

NAVIGATE_TOOL: Dict[str, Any] = {
    "name": "navigate",
    "description": (
        "Navigate the browser to a URL. Use this to visit websites, follow "
        "links you know the address of, or go to a specific page. The result "
        "includes the page you land on."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The full URL to navigate to (e.g., 'https://www.example.com')"
            }
        },
        "required": ["url"]
    }
}

READ_PAGE_TOOL: Dict[str, Any] = {
    "name": "read_page",
    "description": (
        "Re-read the current page as a snapshot of elements and refs, for "
        "ACTING on it. Every navigate, click, type and wait result already "
        "ends with this snapshot, so you only need this when the page may "
        "have changed on its own (slow render, redirect) or when a ref you "
        "tried was rejected as stale. Calling it again on an unchanged page "
        "returns the same snapshot. To read a page's content, use read_text."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": []
    }
}

READ_TEXT_TOOL: Dict[str, Any] = {
    "name": "read_text",
    "description": (
        "Return the current page's main content as plain text, in full, for "
        "READING. Use this whenever the task is to read, extract or summarise "
        "what a page says: it returns the whole article or document without "
        "navigation, sidebars or element refs, where the snapshot shows only "
        "the top of a long page. It cannot be used to click or type; refs "
        "come from the snapshot."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": []
    }
}

CLICK_TOOL: Dict[str, Any] = {
    "name": "click",
    "description": (
        "Click an element on the page. Pass the element's ref exactly as it "
        "appears in your most recent page snapshot (e.g. 'e11' for "
        "'button \"Sign in\" [ref=e11]'). Works for buttons, links, "
        "checkboxes, tabs and any other clickable element. The result "
        "includes the page after the click."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "ref": {
                "type": "string",
                "description": "Element ref from the page snapshot, e.g. 'e11'"
            }
        },
        "required": ["ref"]
    }
}

TYPE_TOOL: Dict[str, Any] = {
    "name": "type",
    "description": (
        "Type text into an input field. Pass the field's ref exactly as it "
        "appears in your most recent page snapshot (e.g. 'e8' for "
        "'textbox \"Username\" [ref=e8]'). The field is cleared first. The "
        "result includes the page after typing."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "ref": {
                "type": "string",
                "description": "Ref of the input field from the page snapshot, e.g. 'e8'"
            },
            "text": {
                "type": "string",
                "description": "The text to type into the field"
            }
        },
        "required": ["ref", "text"]
    }
}

WAIT_TOOL: Dict[str, Any] = {
    "name": "wait",
    "description": (
        "Wait for a specified number of seconds, then re-read the page. Use "
        "this when a page is loading dynamic content or has not finished "
        "updating after an action. Maximum 10 seconds."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "seconds": {
                "type": "number",
                "description": "Number of seconds to wait (0.5 to 10)"
            }
        },
        "required": ["seconds"]
    }
}

GET_CREDENTIALS_TOOL: Dict[str, Any] = {
    "name": "get_credentials",
    "description": (
        "Look up login credentials for a service. Returns username, password, "
        "and login URL if configured. Use this before logging into a website. "
        "Credentials are read-only and managed by the user. "
        "If a 'dashboard_url' field is present, navigate there after logging in "
        "instead of relying on the post-login redirect."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "description": "Service name to look up (e.g., 'twitter', 'gmail')"
            }
        },
        "required": ["service"]
    }
}


def get_browser_tool_definitions() -> List[Dict[str, Any]]:
    """
    Get all browser tool definitions for the delegate sub-agent.

    Returns:
        List of Anthropic-shaped tool definition dicts
    """
    return [
        NAVIGATE_TOOL,
        READ_PAGE_TOOL,
        READ_TEXT_TOOL,
        CLICK_TOOL,
        TYPE_TOOL,
        WAIT_TOOL,
        GET_CREDENTIALS_TOOL,
    ]


# Statuses that mean "this host is refusing a bot", as distinct from "this
# page is missing". Retrying a sibling endpoint of the same host almost never
# clears one, and every attempt costs a round: a delegation can spend most
# of its rounds cycling one search engine's endpoints, all refusing, and run
# out mid-extraction on the source that did work.
_REFUSED_STATUSES = frozenset({401, 403, 405, 418, 429, 451, 503})


def status_guidance(status: Any) -> str:
    """What a non-OK status should tell the delegate about its NEXT move.

    Guidance, not enforcement: the delegate can still retry if it has reason
    to. The point is that a refusal reads as a refusal instead of as an
    ordinary page it should keep poking at.
    """
    if not isinstance(status, int) or status < 400:
        return ""
    if status in _REFUSED_STATUSES:
        return (
            f"\n\nNOTE: this site refused automated access (HTTP {status}). "
            f"Retrying this host, or another of its endpoints, will almost "
            f"certainly be refused too — go to a different source instead."
        )
    if status == 404:
        return (
            "\n\nNOTE: nothing exists at this URL (HTTP 404). Do not retry it; "
            "find the correct address or use another source."
        )
    return (
        f"\n\nNOTE: this page returned HTTP {status}, so what follows may be "
        f"an error page rather than the content you wanted."
    )


async def _with_page(page, action: str) -> PageResult:
    """Pair an action's outcome line with the resulting page.

    The one place the "every result carries the page" invariant is
    implemented, so no handler can forget it.
    """
    return PageResult(action=action, page=await read_page(page))


# =============================================================================
# BROWSER TOOL EXECUTOR
# =============================================================================

class BrowserToolExecutor:
    """
    Executes browser tools for the delegate sub-agent.

    Manages the BrowserEngine lifecycle and routes tool calls to the
    appropriate handlers. Handles the async-to-sync bridge since the
    delegate's tool loop is synchronous.
    """

    def __init__(
        self,
        sessions_dir: Path,
        credentials_path: Path,
        event_loop: asyncio.AbstractEventLoop,
        tools: Optional[Iterable[str]] = None,
    ):
        """
        Initialize the browser tool executor.

        Args:
            sessions_dir: Directory for per-service browser session persistence
            credentials_path: Path to the read-only credentials.toml file
            event_loop: Asyncio event loop for running async Playwright calls
            tools: The tool names to REGISTER; None means all of them. A
                   name left out has no handler, so a call to it fails as
                   "not available on this errand" before touching the
                   browser. This is how a read errand has no hands.
        """
        from agency.tools.browser.engine import BrowserEngine

        self._engine = BrowserEngine(sessions_dir=sessions_dir)
        self._credentials_path = credentials_path
        self._loop = event_loop

        # Every secret this executor has handed to the model, so it can be
        # kept out of everything else. The model still receives it once, from
        # get_credentials — it has to, to type it. What this prevents is the
        # secret being echoed back on every subsequent round: an ARIA snapshot
        # renders a filled password field's value in plaintext, and every
        # page-changing tool result carries a snapshot, so an unredacted
        # credential would be re-sent to the model provider for the rest of
        # the delegation and would land in the process panel and logs.
        self._secrets: set = set()

        all_handlers: Dict[str, Callable] = {
            "navigate": self._exec_navigate,
            "read_page": self._exec_read_page,
            "read_text": self._exec_read_text,
            "click": self._exec_click,
            "type": self._exec_type,
            "wait": self._exec_wait,
            "get_credentials": self._exec_get_credentials,
        }
        wanted = set(all_handlers) if tools is None else set(tools)
        unknown = wanted - set(all_handlers)
        if unknown:
            raise ValueError(f"Unknown browser tools: {sorted(unknown)}")
        self._handlers: Dict[str, Callable] = {
            name: fn for name, fn in all_handlers.items() if name in wanted
        }
        # Known tools this errand was not given, so the refusal can say so.
        self._withheld = set(all_handlers) - wanted

    def execute(
        self,
        tool_name: str,
        tool_input: Dict[str, Any],
        tool_use_id: str
    ) -> Dict[str, Any]:
        """
        Execute a browser tool call.

        Args:
            tool_name: Name of the tool
            tool_input: Structured input from the model
            tool_use_id: Unique ID for result correlation

        Returns:
            Dict with 'tool_use_id', 'content', optional 'is_error', and —
            for a result that carries a page — 'condensed', the form the
            result takes once a later result has superseded it (see the
            module docstring for the contract).
        """
        handler_fn = self._handlers.get(tool_name)
        if not handler_fn:
            if tool_name in self._withheld:
                log_warning(
                    f"Delegate browser agent called withheld tool: {tool_name}"
                )
                return {
                    "tool_use_id": tool_use_id,
                    "content": (
                        f"{tool_name} is not available on this errand: it is "
                        f"read-only, with no logins, clicking or typing. "
                        f"Available: {list(self._handlers.keys())}. If the "
                        f"task cannot be done by reading, report that."
                    ),
                    "is_error": True
                }
            log_warning(f"Delegate browser agent called unknown tool: {tool_name}")
            return {
                "tool_use_id": tool_use_id,
                "content": f"Unknown tool: {tool_name}. Available: {list(self._handlers.keys())}",
                "is_error": True
            }

        try:
            outcome: Union[str, PageResult] = handler_fn(tool_input)
            condensed = None
            if isinstance(outcome, PageResult):
                content = f"{outcome.action}\n\n{outcome.page}"
                condensed = f"{outcome.action}\n\n{SUPERSEDED_PAGE_NOTE}"
            else:
                content = outcome
            # get_credentials is the one result that must NOT be redacted —
            # it is where the model legitimately receives the secret. Every
            # other result is scrubbed, so the secret appears once instead of
            # in every snapshot for the rest of the delegation. The condensed
            # form is scrubbed too: a type() action line echoes what was typed.
            if tool_name != "get_credentials":
                content = self._redact(content)
                if condensed is not None:
                    condensed = self._redact(condensed)
            result = {
                "tool_use_id": tool_use_id,
                "content": content
            }
            if condensed is not None:
                result["condensed"] = condensed
            return result
        except BrowserToolError as e:
            # Expected, delegate-fixable: a stale ref, a page that would not
            # load. Warn rather than error — the sub-agent re-reads and retries.
            log_warning(f"Browser tool {tool_name}: {e}")
            return {
                "tool_use_id": tool_use_id,
                "content": str(e),
                "is_error": True
            }
        except Exception as e:
            log_error(f"Browser tool error ({tool_name}): {e}")
            return {
                "tool_use_id": tool_use_id,
                "content": f"Tool error: {str(e)}",
                "is_error": True
            }

    def _register_secrets(self, cred: Dict[str, Any]) -> None:
        """Remember a service's secret values so they can be redacted later.

        URLs are skipped — the delegate must navigate to them, and redacting
        one would break the login it was fetched for. Very short values are
        skipped too: a 3-character value would redact unrelated text.
        """
        for key, value in cred.items():
            if not isinstance(value, str) or len(value) < 4:
                continue
            if key.lower().endswith("url"):
                continue
            self._secrets.add(value)

    def _redact(self, text: str) -> str:
        """Replace every known secret in `text`."""
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "[redacted]")
        return text

    def _run_async(self, coro):
        """Run an async coroutine synchronously on the event loop."""
        return self._loop.run_until_complete(coro)

    async def close(self):
        """Shut down the browser engine."""
        await self._engine.close()

    # =========================================================================
    # TOOL HANDLERS
    # =========================================================================

    def _exec_navigate(self, input: Dict) -> str:
        """Navigate to a URL and return the page."""
        url = str(input.get("url") or "").strip()
        if not url:
            raise BrowserToolError("No url provided")

        # A bare domain gets https://. Anything carrying its own scheme is
        # either already fine or unsupported — blindly prepending to the
        # latter builds nonsense like "https://view-source:https://..." and
        # fails with a DNS error that says nothing about the real problem
        # (for example a delegate trying view-source: on a paywall).
        # A digit after the colon means host:port, not a scheme.
        scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):(?![0-9])", url)
        if scheme:
            if scheme.group(1).lower() not in ("http", "https"):
                raise BrowserToolError(
                    f"Cannot navigate to a '{scheme.group(1)}:' URL — only "
                    f"http and https are supported. Use the page's normal URL."
                )
        else:
            url = "https://" + url

        async def _navigate():
            page = await self._engine.get_page()
            try:
                response = await page.goto(
                    url, wait_until="domcontentloaded", timeout=30000
                )
            except Exception as e:
                raise BrowserToolError(
                    f"Could not load {url}: {e}\nStill on {page.url}"
                )
            status = response.status if response else "unknown"
            # Guidance goes in the action line, above the page — a snapshot can
            # be long or truncated, and this must not be buried under it.
            return await _with_page(
                page,
                f"Navigated to {page.url} (HTTP {status})"
                + status_guidance(status),
            )

        return self._run_async(_navigate())

    def _exec_read_page(self, input: Dict) -> PageResult:
        """Re-read the current page as a snapshot."""
        async def _read():
            page = await self._engine.get_page()
            return await _with_page(page, "Re-read the page")

        return self._run_async(_read())

    def _exec_read_text(self, input: Dict) -> str:
        """The current page's main content as text. No page attached: this
        IS the reading, and it must survive later rounds, so it is returned
        plain rather than as a PageResult."""
        async def _read():
            page = await self._engine.get_page()
            return await read_text(page)

        return self._run_async(_read())

    def _exec_click(self, input: Dict) -> str:
        """Click the element a snapshot ref points at, and return the page."""
        ref = input.get("ref")

        async def _click():
            page = await self._engine.get_page()
            element = locate_ref(page, ref)
            await assert_present(element, ref)

            await element.click(timeout=5000)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=3000)
            except Exception:
                pass  # A click that doesn't navigate is normal.

            return await _with_page(page, f"Clicked {ref}")

        return self._run_async(_click())

    def _exec_type(self, input: Dict) -> str:
        """Type into the element a snapshot ref points at, and return the page."""
        ref = input.get("ref")
        text = input.get("text", "")
        if not text:
            raise BrowserToolError("No text provided")

        async def _type():
            page = await self._engine.get_page()
            element = locate_ref(page, ref)
            await assert_present(element, ref)

            # fill() clears the field and sets the value in one step, and
            # works on contenteditable as well as inputs.
            await element.fill(text, timeout=5000)

            shown = text if len(text) <= 50 else text[:50] + "..."
            return await _with_page(page, f'Typed into {ref}: "{shown}"')

        return self._run_async(_type())

    def _exec_wait(self, input: Dict) -> str:
        """Wait, then return the page."""
        try:
            seconds = float(input.get("seconds", 1))
        except (TypeError, ValueError):
            raise BrowserToolError("seconds must be a number between 0.5 and 10")

        seconds = max(0.5, min(10, seconds))

        async def _wait():
            page = await self._engine.get_page()
            await page.wait_for_timeout(int(seconds * 1000))
            return await _with_page(page, f"Waited {seconds}s")

        return self._run_async(_wait())

    def _exec_get_credentials(self, input: Dict) -> str:
        """Look up credentials for a service."""
        service = str(input.get("service") or "").strip()
        if not service:
            raise BrowserToolError("No service name provided")

        from agency.tools.browser.credentials import get_credential, list_services

        cred = get_credential(self._credentials_path, service)
        if cred is None:
            available = list_services(self._credentials_path)
            if available:
                return (
                    f"No credentials found for '{service}'. "
                    f"Available services: {', '.join(available)}"
                )
            return (
                f"No credentials found for '{service}'. "
                f"The credentials file is empty or missing."
            )

        self._register_secrets(cred)

        # Format credential info (password is included intentionally —
        # the delegate needs it for login automation, and the credential
        # stays inside the ephemeral sub-agent context)
        parts = [f"Credentials for '{service}':"]
        for key, value in cred.items():
            parts.append(f"  {key}: {value}")

        # Auto-load session for this service if browser is initialized
        if self._engine.is_initialized:
            try:
                loaded = self._run_async(self._engine.load_session(service))
                if loaded:
                    parts.append(f"\n(Existing browser session loaded for '{service}')")
            except Exception:
                pass

        return "\n".join(parts)
