"""
Tests for the Gemini explicit prefix cache (llm/gemini_cache.py) and its
wiring in llm/gemini_client.py.

Everything here runs offline against a stubbed google.genai surface: the
cache registry is pure, and the client is exercised with an injected fake SDK
client whose `caches.create` / `models.generate_content(_stream)` record what
they were sent. What the API actually ACCEPTS was settled live by
`scripts/check_gemini.py --probe-cache` (both models green, findings in the
plan); these tests pin the behavior on our side of the wire:

  - the key covers exactly the prefix bytes (model, system, tools, grounding);
  - a hit is reused, expiry recreates, "too small" is memoized, other create
    failures go uncached and retry next time;
  - a cached request omits system_instruction/tools/tool_config and carries
    cached_content; an uncached one carries the prefix inline (unchanged);
  - the router hint gates it: cache=False (pulses etc.) and the kill switches
    never touch the caches API;
  - a cached request the API rejects is retried uncached, once, with the
    entry dropped; transient errors propagate untouched;
  - streaming does the same, with the fallback happening before any chunk
    reaches the user.

Run: python -m pytest tests/test_gemini_cache.py
"""

import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Stub core.logger so the client and cache modules import without the
# runtime/DB stack (same approach as test_gemini_translation.py).
if "core" not in sys.modules:
    sys.modules["core"] = types.ModuleType("core")
_log = types.ModuleType("core.logger")
for _name in ("log_info", "log_warning", "log_error", "log_success"):
    setattr(_log, _name, lambda *a, **k: None)
sys.modules["core.logger"] = _log


class _Passthrough:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _install_google_stub():
    g = types.ModuleType("google")
    genai = types.ModuleType("google.genai")
    gtypes = types.ModuleType("google.genai.types")
    for name in ("Tool", "FunctionDeclaration", "GenerateContentConfig",
                 "ThinkingConfig", "GoogleSearch", "ToolConfig",
                 "AutomaticFunctionCallingConfig", "HttpOptions",
                 "HttpRetryOptions", "CreateCachedContentConfig"):
        setattr(gtypes, name, _Passthrough)
    genai.types = gtypes
    genai.Client = _Passthrough
    g.genai = genai
    sys.modules["google"] = g
    sys.modules["google.genai"] = genai
    sys.modules["google.genai.types"] = gtypes


_install_google_stub()

import config  # noqa: E402  (real config; flags monkeypatched per test)
from llm import gemini_client as _gc  # noqa: E402
from llm.gemini_cache import (  # noqa: E402
    GeminiPrefixCache, prefix_key, EXPIRY_MARGIN_SECONDS, CACHE_DISPLAY_NAME)


TOOL = {"name": "get_weather", "description": "Weather by city",
        "input_schema": {"type": "object",
                         "properties": {"city": {"type": "string"}},
                         "required": ["city"]}}


def _usage(prompt=6000, out=5, cached=0):
    return types.SimpleNamespace(prompt_token_count=prompt, candidates_token_count=out,
                                 cached_content_token_count=cached)


def _resp(text="ok", usage=None):
    part = types.SimpleNamespace(text=text, thought=False, function_call=None,
                                 thought_signature=None, inline_data=None)
    content = types.SimpleNamespace(parts=[part])
    return types.SimpleNamespace(candidates=[types.SimpleNamespace(content=content)],
                                 prompt_feedback=None, usage_metadata=usage or _usage())


def _chunk(text="ok", usage=None):
    return types.SimpleNamespace(text=text, function_calls=None, candidates=[],
                                 prompt_feedback=None, usage_metadata=usage)


class _ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class FakeSDK:
    """Records every caches.create and generate call; scripted failures."""

    def __init__(self, create_error=None, generate_errors=None, cache_tokens=5815):
        self.creates = []
        self.generates = []
        self.create_error = create_error
        self.generate_errors = list(generate_errors or [])
        self.cache_tokens = cache_tokens
        self._n = 0
        self.caches = types.SimpleNamespace(create=self._create)
        self.models = types.SimpleNamespace(generate_content=self._generate,
                                            generate_content_stream=self._stream)

    def _create(self, model, config):
        self.creates.append((model, config))
        if self.create_error is not None:
            raise self.create_error
        self._n += 1
        return types.SimpleNamespace(
            name=f"cachedContents/entry-{self._n}",
            usage_metadata=types.SimpleNamespace(total_token_count=self.cache_tokens))

    def _maybe_fail(self):
        if self.generate_errors:
            err = self.generate_errors.pop(0)
            if err is not None:
                raise err

    def _generate(self, model, contents, config):
        self.generates.append(config)
        self._maybe_fail()
        cached = self.cache_tokens if getattr(config, "cached_content", None) else 0
        return _resp(usage=_usage(prompt=6000, out=5, cached=cached))

    def _stream(self, model, contents, config):
        self.generates.append(config)
        self._maybe_fail()
        cached = self.cache_tokens if getattr(config, "cached_content", None) else 0
        return iter([_chunk("Hel"), _chunk("lo", usage=_usage(6000, 5, cached))])


@pytest.fixture
def cache_on(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "GEMINI_EXPLICIT_CACHE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "GEMINI_EXPLICIT_CACHE_TTL_SECONDS", 3600, raising=False)


def _client(sdk):
    client = _gc.GeminiClient(api_key="test-key")
    client._client = sdk
    return client


def _chat(client, sdk=None, cache=True, **kw):
    return client.chat(messages=[{"role": "user", "content": "hi"}],
                       system_prompt="You are Nova.", tools=[TOOL],
                       cache=cache, **kw)


# ---------------------------------------------------------------------------
# prefix_key
# ---------------------------------------------------------------------------

def test_prefix_key_is_stable_and_covers_every_prefix_input():
    base = prefix_key("gemini-3.8-flash", "sys", [{"name": "a"}], False)
    assert base == prefix_key("gemini-3.8-flash", "sys", [{"name": "a"}], False)
    assert base != prefix_key("gemini-3.1-pro-preview", "sys", [{"name": "a"}], False)
    assert base != prefix_key("gemini-3.8-flash", "sys2", [{"name": "a"}], False)
    assert base != prefix_key("gemini-3.8-flash", "sys", [{"name": "b"}], False)
    assert base != prefix_key("gemini-3.8-flash", "sys", [{"name": "a"}], True)
    # None and empty are the same prefix.
    assert prefix_key("m", None, None, False) == prefix_key("m", "", [], False)


# ---------------------------------------------------------------------------
# GeminiPrefixCache
# ---------------------------------------------------------------------------

def test_registry_creates_once_then_hits():
    sdk = FakeSDK()
    reg = GeminiPrefixCache(3600, clock=lambda: 1000.0)
    name, created = reg.get_or_create(sdk, "m", "k", lambda: {"x": 1})
    assert name == "cachedContents/entry-1" and created == 5815
    name2, created2 = reg.get_or_create(sdk, "m", "k", lambda: {"x": 1})
    assert name2 == name and created2 == 0
    assert len(sdk.creates) == 1 and len(reg) == 1


def test_registry_recreates_after_ttl_minus_margin():
    sdk = FakeSDK()
    now = [1000.0]
    reg = GeminiPrefixCache(3600, clock=lambda: now[0])
    first, _ = reg.get_or_create(sdk, "m", "k", dict)
    now[0] = 1000.0 + 3600 - EXPIRY_MARGIN_SECONDS - 1
    assert reg.get_or_create(sdk, "m", "k", dict)[0] == first
    now[0] += 2  # past the margin
    second, created = reg.get_or_create(sdk, "m", "k", dict)
    assert second != first and created == 5815
    assert len(sdk.creates) == 2


def test_registry_memoizes_too_small_and_retries_other_failures():
    small = FakeSDK(create_error=_ApiError(
        400, "Cached content is too small. total_token_count=315, min_total_token_count=1024"))
    reg = GeminiPrefixCache(3600, clock=lambda: 0.0)
    assert reg.get_or_create(small, "m", "k", dict) == (None, 0)
    assert reg.get_or_create(small, "m", "k", dict) == (None, 0)
    assert len(small.creates) == 1  # memoized: not retried every turn

    flaky = FakeSDK(create_error=_ApiError(503, "unavailable"))
    reg2 = GeminiPrefixCache(3600, clock=lambda: 0.0)
    assert reg2.get_or_create(flaky, "m", "k", dict) == (None, 0)
    flaky.create_error = None
    assert reg2.get_or_create(flaky, "m", "k", dict)[0] == "cachedContents/entry-1"
    assert len(flaky.creates) == 2  # a transient create failure IS retried


def test_registry_invalidate_forgets_without_deleting_server_side():
    sdk = FakeSDK()
    reg = GeminiPrefixCache(3600, clock=lambda: 0.0)
    reg.get_or_create(sdk, "m", "k", dict)
    reg.invalidate("k")
    reg.invalidate(None)  # tolerated
    assert len(reg) == 0
    assert not hasattr(sdk.caches, "delete")  # never called, never needed


# ---------------------------------------------------------------------------
# Client wiring: what the request carries
# ---------------------------------------------------------------------------

def test_cached_turn_moves_prefix_into_the_cache_and_off_the_request(cache_on):
    sdk = FakeSDK()
    client = _client(sdk)
    out = _chat(client, enable_web_search=True)
    assert out.success and out.text == "ok"

    # The cache object got the whole prefix: system + tools + search + tool_config.
    model, cfg = sdk.creates[0]
    assert model == client.model
    assert cfg.ttl == "3600s" and cfg.display_name == CACHE_DISPLAY_NAME
    assert "You are Nova." in cfg.system_instruction
    assert _gc.GEMINI_NATIVE_SEARCH_NOTICE in cfg.system_instruction
    tool_kinds = [list(t.__dict__) for t in cfg.tools]
    assert ["function_declarations"] in tool_kinds and ["google_search"] in tool_kinds
    assert cfg.tool_config.include_server_side_tool_invocations is True

    # The request carried ONLY the reference and per-request knobs. (The
    # AFC-disable is client-side, never sent, so it is allowed to stay.)
    req = sdk.generates[0]
    assert req.cached_content == "cachedContents/entry-1"
    for forbidden in ("system_instruction", "tools", "tool_config"):
        assert not hasattr(req, forbidden), forbidden
    assert req.automatic_function_calling.disable is True
    assert req.max_output_tokens

    # Accounting: creation reported as the write; prompt split as uncached + read.
    assert out.cache_creation_input_tokens == 5815
    assert out.cache_read_input_tokens == 5815
    assert out.input_tokens == 6000 - 5815

    # Second turn, same prefix: no new create, no write, still cached.
    out2 = _chat(client, enable_web_search=True)
    assert len(sdk.creates) == 1
    assert out2.cache_creation_input_tokens == 0
    assert sdk.generates[1].cached_content == "cachedContents/entry-1"


def test_prefix_change_creates_a_new_entry(cache_on):
    sdk = FakeSDK()
    client = _client(sdk)
    _chat(client)
    _chat(client, enable_web_search=True)          # grounding flips -> new key
    client.chat(messages=[{"role": "user", "content": "hi"}],
                system_prompt="You are Nova. (tier 2 changed)", tools=[TOOL], cache=True)
    assert len(sdk.creates) == 3
    assert len({c.cached_content for c in sdk.generates}) == 3


def test_uncached_callers_never_touch_the_caches_api(cache_on):
    sdk = FakeSDK()
    client = _client(sdk)
    out = _chat(client, cache=False)  # pulses, delegation, scripts
    assert out.success
    assert sdk.creates == []
    req = sdk.generates[0]
    assert not hasattr(req, "cached_content")
    assert "You are Nova." in req.system_instruction and req.tools
    assert out.cache_creation_input_tokens == 0


@pytest.mark.parametrize("flag", ["GEMINI_EXPLICIT_CACHE_ENABLED", "PROMPT_CACHE_ENABLED"])
def test_kill_switches_bypass_the_cache(cache_on, monkeypatch, flag):
    monkeypatch.setattr(config, flag, False, raising=False)
    sdk = FakeSDK()
    out = _chat(_client(sdk))
    assert out.success and sdk.creates == []
    assert not hasattr(sdk.generates[0], "cached_content")


def test_create_failure_falls_back_to_the_plain_request(cache_on):
    sdk = FakeSDK(create_error=_ApiError(500, "boom"))
    out = _chat(_client(sdk))
    assert out.success and out.text == "ok"
    assert len(sdk.creates) == 1
    assert not hasattr(sdk.generates[0], "cached_content")
    assert "You are Nova." in sdk.generates[0].system_instruction


# ---------------------------------------------------------------------------
# Client wiring: a cached request the API refuses
# ---------------------------------------------------------------------------

def test_rejected_cached_request_is_retried_uncached_once_and_entry_dropped(cache_on):
    sdk = FakeSDK(generate_errors=[_ApiError(404, "CachedContent not found")])
    client = _client(sdk)
    out = _chat(client)
    assert out.success and out.text == "ok"
    assert len(sdk.generates) == 2
    assert sdk.generates[0].cached_content == "cachedContents/entry-1"
    assert not hasattr(sdk.generates[1], "cached_content")
    assert "You are Nova." in sdk.generates[1].system_instruction
    # Entry dropped: the next turn recreates rather than reusing the dead name.
    _chat(client)
    assert len(sdk.creates) == 2
    assert sdk.generates[2].cached_content == "cachedContents/entry-2"


def test_transient_error_on_cached_request_propagates_and_keeps_entry(cache_on):
    sdk = FakeSDK(generate_errors=[_ApiError(429, "rate limited")])
    client = _client(sdk)
    out = _chat(client)
    assert not out.success and out.error_type == "rate_limited"
    assert len(sdk.generates) == 1  # no uncached retry for a transient
    _chat(client)
    assert len(sdk.creates) == 1    # entry kept; reused next turn
    assert sdk.generates[1].cached_content == "cachedContents/entry-1"


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------

def _stream(client, cache=True):
    return list(client.chat_stream(messages=[{"role": "user", "content": "hi"}],
                                   system_prompt="You are Nova.", tools=[TOOL],
                                   cache=cache))


def test_stream_uses_cache_and_reports_creation_on_terminal_state(cache_on):
    sdk = FakeSDK()
    out = _stream(_client(sdk))
    texts = [c for c, _ in out if c]
    final = out[-1][1]
    assert texts == ["Hel", "lo"] and final.stop_reason == "end_turn"
    assert sdk.generates[0].cached_content == "cachedContents/entry-1"
    assert final.cache_creation_input_tokens == 5815
    assert final.cache_read_input_tokens == 5815
    assert final.input_tokens == 6000 - 5815


def test_stream_falls_back_uncached_before_any_chunk_reaches_the_user(cache_on):
    sdk = FakeSDK(generate_errors=[_ApiError(400, "CachedContent can not be used")])
    client = _client(sdk)
    out = _stream(client)
    texts = [c for c, _ in out if c]
    final = out[-1][1]
    assert texts == ["Hel", "lo"] and final.stop_reason == "end_turn"
    assert len(sdk.generates) == 2
    assert not hasattr(sdk.generates[1], "cached_content")
    assert final.cache_read_input_tokens == 0
    # The next turn recreates: the dead entry was dropped.
    _stream(client)
    assert len(sdk.creates) == 2


def test_stream_uncached_path_is_unchanged(cache_on):
    sdk = FakeSDK()
    out = _stream(_client(sdk), cache=False)
    final = out[-1][1]
    assert final.text == "Hello" and sdk.creates == []
    assert "You are Nova." in sdk.generates[0].system_instruction


def test_open_stream_handles_an_empty_stream():
    sdk = types.SimpleNamespace(models=types.SimpleNamespace(
        generate_content_stream=lambda **kw: iter([])))
    assert list(_gc.GeminiClient._open_stream(sdk, "m", [], None)) == []
