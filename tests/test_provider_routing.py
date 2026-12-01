"""
Tests for provider inference from model IDs (llm/router.provider_for_model)
and the within-provider failover wiring.

This pins the single seam that decides which client/credentials/failover table
a user-selected model string routes to. A regression here would silently send a
Gemini model to the Anthropic SDK (or vice versa), so every prefix case plus
the empty/unknown fallbacks are asserted.

It does NOT call any API. router.py is loaded by path with core.logger stubbed
so the pure routing helpers are testable without the DB/runtime stack (mirrors
tests/test_model_effort.py).

Run: python -m pytest tests/test_provider_routing.py   (or run this file directly)
"""

import importlib.util
import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROUTER_PATH = _REPO_ROOT / "llm" / "router.py"

# Allow `import config` when this file is run directly (python tests/<file>.py),
# where sys.path[0] is the tests/ dir rather than the repo root.
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Stub the modules router.py imports at top level so loading it doesn't drag in
# the real logger / anthropic client / health stack. Only the pure helpers
# (provider_for_model, _get_failover_model) are exercised.
# config.py calls `from dotenv import load_dotenv` at import time; stub it so the
# test can read the real failover tables without python-dotenv installed.
if "dotenv" not in sys.modules:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = _dotenv

if "core" not in sys.modules:
    sys.modules["core"] = types.ModuleType("core")
_log = types.ModuleType("core.logger")
for _name in ("log_info", "log_warning", "log_error", "log_success"):
    setattr(_log, _name, lambda *a, **k: None)
sys.modules["core.logger"] = _log

# router.py does `from llm.anthropic_client import AnthropicClient, ...` at top
# level. Stub that module with the names router references so the import
# succeeds without pulling in the real (heavy) client. (router's shared
# dataclasses come from llm.types, which is real, dependency-free, and loads
# fine via the `llm` package path set up below.)
_ac_stub = types.ModuleType("llm.anthropic_client")
for _name in ("AnthropicClient", "AnthropicResponse", "ToolCall",
              "StreamingState", "StreamPhase", "get_anthropic_client"):
    setattr(_ac_stub, _name, type(_name, (), {}))
# Canned caps so the provider-aware dispatcher's Anthropic branch is exercised
# without the real (heavy) client. The Gemini branch uses the real gemini_client.
_ac_stub.get_model_effort_capabilities = lambda m: {
    "effort_levels": ["low", "high"], "effort_default": "high"}
# Canned request-level resolver: echoes what it was asked, tagged, so a test
# can see that the router asked the Anthropic client and with which arguments.
_ac_stub.effort_level_for_request = lambda m, e: f"sent:{e}"
if "llm" not in sys.modules:
    _llm_pkg = types.ModuleType("llm")
    _llm_pkg.__path__ = [str(_ROUTER_PATH.parent)]
    sys.modules["llm"] = _llm_pkg
sys.modules["llm.anthropic_client"] = _ac_stub

_spec = importlib.util.spec_from_file_location("router_under_test", _ROUTER_PATH)
_router = importlib.util.module_from_spec(_spec)
sys.modules["router_under_test"] = _router
_spec.loader.exec_module(_router)

provider_for_model = _router.provider_for_model
LLMProvider = _router.LLMProvider

ANTHROPIC = LLMProvider.ANTHROPIC
GEMINI = LLMProvider.GEMINI


def test_claude_ids_route_to_anthropic():
    for model in ("claude-sonnet-4-6", "claude-opus-5", "claude-opus-4-8",
                  "claude-fable-5", "claude-haiku-4-5", "claude-future-99"):
        assert provider_for_model(model) == ANTHROPIC, model


def test_gemini_ids_route_to_gemini():
    for model in ("gemini-3.8-flash", "gemini-3.1-pro", "gemini-3.1-flash-lite",
                  "gemini-99-ultra"):
        assert provider_for_model(model) == GEMINI, model


def test_unknown_and_empty_default_to_anthropic():
    # Unknown -> safe default (historical behavior preserved). None/"" must not
    # raise — the resolver feeds this with possibly-empty user settings.
    for model in (None, "", "gpt-4o", "mistral-large", "llama-3"):
        assert provider_for_model(model) == ANTHROPIC, repr(model)


def test_gemini_failover_stays_within_provider():
    """Pro<->Flash failover must resolve to a Gemini model, never a Claude one,
    and never escape the provider."""
    import config
    router = _router.LLMRouter.__new__(_router.LLMRouter)  # no __init__ side effects
    for model in config.GEMINI_MODEL_FAILOVER:
        fb = router._get_failover_model(model)
        assert fb is not None, f"{model} has no failover"
        assert provider_for_model(fb) == GEMINI, f"{model} -> {fb} left Gemini"


def test_claude_failover_unchanged():
    """Existing Claude failover table is still consulted for Claude models."""
    import config
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    for model, expected in config.ANTHROPIC_MODEL_FAILOVER.items():
        assert router._get_failover_model(model) == expected, model


def test_failover_eligibility_vocabulary():
    """not_found (retired/renamed model ID) must degrade to the failover model;
    invalid_request (our malformed request) must NOT — it would fail identically
    on the alternate and mask the bug. Live-found 2026-07."""
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    for et in ("overloaded", "rate_limited", "server_error", "timeout",
               "connection_error", "not_found"):
        assert router._is_failover_eligible(et), et
    for et in ("invalid_request", "auth_error", "output_content_filter", None):
        assert not router._is_failover_eligible(et), et


def test_effort_caps_dispatch_by_provider():
    """The UI capability dispatcher must use the Anthropic table for claude IDs
    and the Gemini table for gemini IDs."""
    f = _router.effort_capabilities_for_model
    assert f("claude-sonnet-4-6")["effort_levels"] == ["low", "high"]  # stubbed Anthropic
    # Real Gemini caps: the advertised levels for shipped models (Pro
    # probe-verified, Flash doc-verified), empty for unknown ones (dropdown
    # disables until probed).
    assert f("gemini-3.8-flash")["effort_levels"] == ["low", "medium", "high"]
    assert f("gemini-unknown-99")["effort_levels"] == []


def test_selectable_models_all_resolve_caps():
    """Building the state payload over the real SELECTABLE_MODELS list (as
    _send_state does) must not raise and must include the Gemini entries."""
    import config
    caps = {m["id"]: _router.effort_capabilities_for_model(m["id"])
            for m in config.SELECTABLE_MODELS}
    assert "gemini-3.8-flash" in caps and "gemini-3.1-pro-preview" in caps
    assert caps["gemini-3.1-pro-preview"]["effort_levels"] == ["low", "medium", "high"]
    assert "gemini-4-argon" in caps
    assert caps["gemini-4-argon"]["effort_levels"] == ["low", "medium", "high"]
    assert caps["gemini-4-argon"]["effort_default"] == "medium"
    assert "gemini-4-hydrogen" in caps
    assert caps["gemini-4-hydrogen"]["effort_levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["gemini-4-hydrogen"]["effort_default"] == "high"
    assert "gemini-4-neon" in caps
    assert caps["gemini-4-neon"]["effort_levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["gemini-4-neon"]["effort_default"] == "high"
    # The Gemini 4 entries sit together at the head of the Gemini group.
    ids = [m["id"] for m in config.SELECTABLE_MODELS]
    assert ids.index("gemini-4-hydrogen") == ids.index("gemini-4-argon") + 1
    assert ids.index("gemini-4-neon") == ids.index("gemini-4-hydrogen") + 1
    assert config.GEMINI_MODEL_FAILOVER["gemini-4-hydrogen"] == "gemini-3.8-flash"
    assert "gemini-4-hydrogen" not in config.GEMINI_MODEL_FAILOVER.values()
    assert config.GEMINI_MODEL_FAILOVER["gemini-4-neon"] == "gemini-3.1-pro-preview"
    assert "gemini-4-neon" not in config.GEMINI_MODEL_FAILOVER.values()
    # Every entry has the two keys the front-end reads.
    for c in caps.values():
        assert "effort_levels" in c and "effort_default" in c


def _install_user_settings(conversation_model="claude-sonnet-4-6",
                           action_pulse_model=None, action_pulse_effort="high"):
    """Stub core.user_settings.get_user_settings with a chosen conversation
    model so resolve_model_and_effort() can run without the DB."""
    us = types.ModuleType("core.user_settings")

    class _S:
        pass
    s = _S()
    s.conversation_model = conversation_model
    s.action_pulse_model = action_pulse_model or conversation_model
    s.conversation_effort = "high"
    s.action_pulse_effort = action_pulse_effort
    us.get_user_settings = lambda: s
    sys.modules["core.user_settings"] = us


def test_model_facts_come_from_the_selectable_row():
    """What Nova is told about a model is its SELECTABLE_MODELS row. A model
    with no row keeps its ID as the label and has no cutoff on record."""
    f = _router.model_facts
    assert f("claude-sonnet-4-6", "high") == {
        "id": "claude-sonnet-4-6", "label": "Sonnet 4.6", "effort": "high",
        "training_cutoff": "2026-01", "reliable_cutoff": "2025-08"}
    opus = f("claude-opus-5-5", None)
    assert (opus["training_cutoff"], opus["reliable_cutoff"], opus["effort"]) == \
        ("2026-06", None, None)
    assert f("gemini-3.1-flash-live-preview", None) == {
        "id": "gemini-3.1-flash-live-preview",
        "label": "gemini-3.1-flash-live-preview", "effort": None,
        "training_cutoff": None, "reliable_cutoff": None}


def test_answering_model_facts_names_the_model_for_that_task_type():
    """The prompt must describe the model answering THIS call. A pulse runs on
    a different model and effort than conversation, and the facts must follow
    the task type through the same resolver the send path uses, with the
    effort passed through the provider's own request-level function."""
    import config
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    _install_user_settings("claude-sonnet-4-6", action_pulse_model="gemini-4-argon",
                           action_pulse_effort="xhigh")

    convo = router.answering_model_facts(TaskType.CONVERSATION)
    assert convo["id"] == "claude-sonnet-4-6" and convo["label"] == "Sonnet 4.6"
    assert convo["effort"] == "sent:high"          # asked the Anthropic client
    assert router.answering_model_facts() == convo  # CONVERSATION is the default

    action = router.answering_model_facts(TaskType.PULSE_ACTION)
    assert action["id"] == "gemini-4-argon"
    assert action["effort"] == "medium"            # real Gemini rule: xhigh -> default
    assert action["training_cutoff"] is None       # not on record, stated as such

    presence = router.answering_model_facts(TaskType.PULSE_REFLECTIVE)
    assert presence["id"] == config.ANTHROPIC_MODEL_OPUS
    assert presence["effort"] == f"sent:{config.REFLECTIVE_PULSE_THINKING_EFFORT}"


def test_extraction_resolves_its_own_model_and_effort():
    """Extraction is a fixed-model task that states its own effort.

    It used to return effort=None, meaning "fall back to the global
    ANTHROPIC_THINKING_EFFORT" — which read as though xhigh applied to
    ingestion when in fact no thinking block was ever sent, so no effort
    reached the API at all. The ingestion path now names its own level.
    """
    import config
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    _install_user_settings("gemini-3.8-flash")  # must not leak into extraction

    for tt in (TaskType.EXTRACTION, TaskType.FACT_EXTRACTION):
        model, effort = router.resolve_model_and_effort(tt)
        assert model == config.ANTHROPIC_MODEL_EXTRACTION
        assert effort == config.MEMORY_EXTRACTION_THINKING_EFFORT
        assert effort is not None, "extraction must not fall back to the global default"


def test_extraction_model_supports_the_effort_it_asks_for():
    """The configured extraction effort must survive the client's per-model
    clamp — otherwise it is silently downgraded on every ingestion call."""
    import config
    from llm.anthropic_client import get_model_effort_capabilities
    caps = get_model_effort_capabilities(config.ANTHROPIC_MODEL_EXTRACTION)
    assert config.MEMORY_EXTRACTION_THINKING_EFFORT in caps["effort_levels"], (
        f"{config.ANTHROPIC_MODEL_EXTRACTION} does not accept "
        f"{config.MEMORY_EXTRACTION_THINKING_EFFORT!r}; it would be clamped"
    )


def test_get_provider_for_task_follows_selected_model():
    """A Gemini conversation model must make CONVERSATION route to GEMINI, while
    fixed-model tasks (extraction) stay on Anthropic."""
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)

    _install_user_settings("gemini-3.8-flash")
    assert router.get_provider_for_task(TaskType.CONVERSATION) == GEMINI
    # Extraction uses a fixed claude-* model regardless of user selection.
    assert router.get_provider_for_task(TaskType.EXTRACTION) == ANTHROPIC

    _install_user_settings("claude-opus-4-8")
    assert router.get_provider_for_task(TaskType.CONVERSATION) == ANTHROPIC


def test_send_to_provider_routes_gemini_to_gemini_client():
    """_send_to_provider(GEMINI) must call the Gemini client (not Anthropic) and
    map its response into an LLMResponse tagged with the GEMINI provider."""
    TaskType = _router.TaskType
    LLMResponse = _router.LLMResponse
    _install_user_settings("gemini-3.8-flash")

    captured = {}

    class _FakeGeminiResponse:
        text = "hi from gemini"
        success = True
        input_tokens = 11
        output_tokens = 22
        error = None
        error_type = None
        web_searches_used = 0
        web_fetches_used = 0
        citations = []
        stop_reason = "end_turn"
        tool_calls = []
        raw_content = [{"type": "text", "text": "hi from gemini"}]
        server_tool_details = []
        thinking_text = ""

    class _FakeGeminiClient:
        model = "gemini-3.8-flash"

        def chat(self, **kwargs):
            captured.update(kwargs)
            return _FakeGeminiResponse()

    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._anthropic = None
    router._gemini = _FakeGeminiClient()

    resp = router._send_to_provider(
        provider=GEMINI,
        messages=[{"role": "user", "content": "hello"}],
        system_prompt="sys",
        max_tokens=100,
        temperature=0.7,
        tools=None,
        task_type=TaskType.CONVERSATION,
    )

    assert isinstance(resp, LLMResponse)
    assert resp.provider == GEMINI
    assert resp.success and resp.text == "hi from gemini"
    assert resp.tokens_in == 11 and resp.tokens_out == 22
    # The Gemini client received the resolved Gemini model, not a Claude one.
    assert captured.get("model") == "gemini-3.8-flash"


def _state(stop_reason, error_type=None):
    s = types.SimpleNamespace()
    s.stop_reason = stop_reason
    s._error_type = error_type
    return s


def test_gemini_stream_passthrough():
    """_gemini_chat_stream yields the client's (chunk, state) tuples through."""
    TaskType = _router.TaskType
    final = _state("end_turn")

    class _C:
        def chat_stream(self, **kw):
            yield ("Hello", _state(None))
            yield ("", final)

    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._gemini = _C()
    out = list(router._gemini_chat_stream(
        messages=[], system_prompt=None, task_type=TaskType.CONVERSATION,
        max_tokens=None, temperature=0.7, tools=None,
        model="gemini-3.8-flash", effort=None))
    assert [c for c, _ in out] == ["Hello", ""]
    assert out[-1][1] is final


def test_gemini_stream_failover_on_error_before_content():
    """If the primary Gemini model errors before any content, failover to its
    within-provider alternate and prefix the fallback notice."""
    TaskType = _router.TaskType

    class _C:
        def chat_stream(self, **kw):
            if kw["model"] == "gemini-3.1-pro-preview":  # primary fails
                yield ("", _state("error", "server_error"))
            else:                                     # failover (flash) succeeds
                yield ("recovered", _state(None))
                yield ("", _state("end_turn"))

    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._gemini = _C()
    out = list(router._gemini_chat_stream(
        messages=[], system_prompt=None, task_type=TaskType.CONVERSATION,
        max_tokens=None, temperature=0.7, tools=None,
        model="gemini-3.1-pro-preview", effort=None))
    texts = [c for c, _ in out]
    # The error chunk is suppressed; the failover content is surfaced with notice.
    assert any("recovered" in t for t in texts)
    assert any(t.startswith("⚠") for t in texts)


def test_gemini_stream_failover_tool_only_yields_terminal_state_once():
    """Regression: when failover succeeds with ONLY tool calls (no text), its
    terminal state must reach the caller exactly once — not re-yielded by the
    post-loop error path (which would hand the engine a duplicate state)."""
    TaskType = _router.TaskType
    terminal = _state("tool_use")

    class _C:
        def chat_stream(self, **kw):
            if kw["model"] == "gemini-3.1-pro-preview":  # primary fails pre-content
                yield ("", _state("error", "server_error"))
            else:                                     # failover: tool-only turn
                yield ("", terminal)

    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._gemini = _C()
    out = list(router._gemini_chat_stream(
        messages=[], system_prompt=None, task_type=TaskType.CONVERSATION,
        max_tokens=None, temperature=0.7, tools=None,
        model="gemini-3.1-pro-preview", effort=None))
    terminal_yields = [s for _, s in out if s is terminal]
    assert len(terminal_yields) == 1, f"terminal state yielded {len(terminal_yields)}x"
    # And no error state leaked to the caller.
    assert all(s.stop_reason != "error" for _, s in out)


def test_gemini_stream_failover_also_fails_surfaces_error_once():
    """When primary AND failover both error before content, exactly one
    terminal error state reaches the caller (held back during the loops,
    surfaced once at the end)."""
    TaskType = _router.TaskType

    class _C:
        def chat_stream(self, **kw):
            yield ("", _state("error", "server_error"))

    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._gemini = _C()
    out = list(router._gemini_chat_stream(
        messages=[], system_prompt=None, task_type=TaskType.CONVERSATION,
        max_tokens=None, temperature=0.7, tools=None,
        model="gemini-3.1-pro-preview", effort=None))
    errors = [s for _, s in out if s.stop_reason == "error"]
    assert len(errors) == 1, f"expected exactly one error state, got {len(errors)}"


if __name__ == "__main__":
    import traceback

    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {t.__name__}\n{e}")
        except Exception:
            failed += 1
            print(f"  ERROR {t.__name__}\n{traceback.format_exc()}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)


def test_delegation_model_split_by_caller_path():
    """The two delegation knobs must keep their provider contracts.

    DELEGATION_MODEL feeds agency/delegate_runner.py (watch checks, the
    newspaper wire room), which calls the Anthropic client DIRECTLY — a
    Gemini ID there would be sent to the wrong API. BROWSER_DELEGATION_MODEL
    feeds the Playwright delegate through the router, so it may be any
    provider; by default it is Gemini Flash when a Gemini key is configured
    and falls back to the Haiku structured model when it is not.
    """
    import config
    assert provider_for_model(config.DELEGATION_MODEL) == ANTHROPIC, (
        "DELEGATION_MODEL must stay a claude-* ID: delegate_runner bypasses "
        "the router and talks to the Anthropic client directly")
    if config.GEMINI_API_KEY:
        assert config.BROWSER_DELEGATION_MODEL == config.GEMINI_MODEL_FLASH
        assert provider_for_model(config.BROWSER_DELEGATION_MODEL) == GEMINI
    else:
        assert config.BROWSER_DELEGATION_MODEL == config.DELEGATION_MODEL
        assert provider_for_model(config.BROWSER_DELEGATION_MODEL) == ANTHROPIC


# ---------------------------------------------------------------------------
# Reflective pulse split (2026-09-10): each of the pulse's calls has its own
# task type, model knob, and effort, so a cost change to one never touches the
# presence pass or the global effort dial.
# ---------------------------------------------------------------------------

def test_reflective_pulse_calls_resolve_to_their_own_knobs():
    """Every reflective-pipeline task type must name a model AND an effort
    from config — None would fall back to the global xhigh default, which is
    exactly what the split exists to stop."""
    import config
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    _install_user_settings("gemini-3.8-flash")  # must not leak into fixed tasks

    expected = {
        TaskType.PULSE_REFLECTIVE: (config.ANTHROPIC_MODEL_OPUS,
                                    config.REFLECTIVE_PULSE_THINKING_EFFORT),
        TaskType.METACOGNITION: (config.ANTHROPIC_MODEL_METACOGNITION,
                                 config.METACOGNITION_THINKING_EFFORT),
        TaskType.SELF_MODEL: (config.ANTHROPIC_MODEL_SELF_MODEL,
                              config.SELF_MODEL_THINKING_EFFORT),
        TaskType.CLUSTER_NAMING: (config.CLUSTER_NAMING_MODEL,
                                  config.CLUSTER_NAMING_THINKING_EFFORT),
        TaskType.REGION_PAGES: (config.REGION_PAGE_MODEL,
                                config.REGION_PAGE_THINKING_EFFORT),
        TaskType.PARTICIPANT_DESCRIPTIONS: (config.PARTICIPANT_DESCRIPTION_MODEL,
                                            config.PARTICIPANT_DESCRIPTION_THINKING_EFFORT),
    }
    for tt, (model, effort) in expected.items():
        assert router.resolve_model_and_effort(tt) == (model, effort), tt
        assert effort is not None, f"{tt} must not fall back to the global effort"


def test_presence_pass_is_opus_and_no_longer_xhigh():
    """Phase 3 stays on Opus (identity-bearing) but at its own effort, which
    the 2026-09-10 change set to high. If someone raises it back, this is
    the line to change deliberately."""
    import config
    assert provider_for_model(config.ANTHROPIC_MODEL_OPUS) == ANTHROPIC
    assert config.ANTHROPIC_MODEL_OPUS.startswith("claude-opus")
    assert config.REFLECTIVE_PULSE_THINKING_EFFORT == "high"


def test_presence_pass_runs_on_opus_55_with_opus_5_failover():
    """Moved Opus 5 -> Opus 5.5 on 2026-10-14. Opus 5.5's API effort default
    is "medium", so the explicit "high" above is load-bearing, and the
    failover must land on Opus 5 — the model that ran the pulse before the
    swap — rather than anything cheaper. Change deliberately."""
    import config
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    assert config.ANTHROPIC_MODEL_OPUS == "claude-opus-5-5"
    assert config.PARTICIPANT_DESCRIPTION_MODEL == config.ANTHROPIC_MODEL_OPUS
    fb = router._get_failover_model(config.ANTHROPIC_MODEL_OPUS, _router.TaskType.PULSE_REFLECTIVE)
    assert fb == "claude-opus-5"


def test_self_model_runs_on_opus_55_with_explicit_effort():
    """Phase 2 (self-model) moved Sonnet -> Opus 5.5 on 2026-10-22: the
    paragraph it writes sits in every prompt until the next pulse, so it is
    identity-bearing work like the presence pass. Opus 5.5's API effort
    default is "medium", so the explicit level is load-bearing, and the
    failover must land on Opus 5 like the presence pass. Change
    deliberately."""
    import config
    from llm.anthropic_client import get_model_effort_capabilities
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    assert config.ANTHROPIC_MODEL_SELF_MODEL == "claude-opus-5-5"
    assert config.SELF_MODEL_THINKING_EFFORT == "high"
    assert config.SELF_MODEL_THINKING_EFFORT in get_model_effort_capabilities(
        config.ANTHROPIC_MODEL_SELF_MODEL)["effort_levels"]
    fb = router._get_failover_model(config.ANTHROPIC_MODEL_SELF_MODEL,
                                    _router.TaskType.SELF_MODEL)
    assert fb == "claude-opus-5"


def test_metacognition_and_region_pages_run_on_sonnet():
    """Fixed-schema tool emission (phase 1 bridges) and region-page synthesis
    are Sonnet-shaped work; both must stay Claude (tool loops / Anthropic-only
    thinking flags) and must accept the effort they ask for."""
    import config
    from llm.anthropic_client import get_model_effort_capabilities
    for model, effort in ((config.ANTHROPIC_MODEL_METACOGNITION,
                           config.METACOGNITION_THINKING_EFFORT),
                          (config.REGION_PAGE_MODEL,
                           config.REGION_PAGE_THINKING_EFFORT)):
        assert provider_for_model(model) == ANTHROPIC, model
        assert model.startswith("claude-sonnet"), model
        assert effort in get_model_effort_capabilities(model)["effort_levels"], (
            f"{model} would clamp {effort!r}")


def test_cluster_naming_model_splits_by_gemini_key():
    """Labels go to Gemini Flash when a key is configured and to the Haiku
    structured model otherwise — the browser-delegate contract, reused."""
    import config
    if config.GEMINI_API_KEY:
        assert config.CLUSTER_NAMING_MODEL == config.GEMINI_MODEL_FLASH
        assert provider_for_model(config.CLUSTER_NAMING_MODEL) == GEMINI
    else:
        assert config.CLUSTER_NAMING_MODEL == config.DELEGATION_MODEL
        assert provider_for_model(config.CLUSTER_NAMING_MODEL) == ANTHROPIC
    # The failover target is always the Claude Haiku tier, never Gemini Pro.
    assert provider_for_model(config.CLUSTER_NAMING_FAILOVER_MODEL) == ANTHROPIC
    assert config.CLUSTER_NAMING_FAILOVER_MODEL.startswith("claude-haiku")


def test_task_scoped_failover_crosses_providers_only_for_named_tasks():
    """CLUSTER_NAMING on Gemini Flash must fail over to Haiku (cross-provider,
    safe for a single-shot text call). Without a task type — the streaming
    paths — the same model keeps its within-provider Gemini failover, and a
    task not in the table (the presence pass) is untouched."""
    import config
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)

    fb = router._get_failover_model("gemini-3.8-flash", TaskType.CLUSTER_NAMING)
    assert fb == config.CLUSTER_NAMING_FAILOVER_MODEL
    assert provider_for_model(fb) == ANTHROPIC

    assert router._get_failover_model("gemini-3.8-flash") == \
        config.GEMINI_MODEL_FAILOVER["gemini-3.8-flash"]
    assert router._get_failover_model("gemini-3.8-flash", TaskType.PULSE_REFLECTIVE) == \
        config.GEMINI_MODEL_FAILOVER["gemini-3.8-flash"]
    assert router._get_failover_model("claude-opus-5", TaskType.PULSE_REFLECTIVE) == \
        config.ANTHROPIC_MODEL_FAILOVER["claude-opus-5"]


def test_task_failover_never_returns_the_model_that_just_failed():
    """Claude-only deployment: CLUSTER_NAMING_MODEL is already Haiku, so the
    task table must fall through to the provider table instead of retrying
    the same model."""
    TaskType = _router.TaskType
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    import config
    haiku = config.CLUSTER_NAMING_FAILOVER_MODEL
    assert router._get_failover_model(haiku, TaskType.CLUSTER_NAMING) == \
        config.ANTHROPIC_MODEL_FAILOVER.get(haiku)


def test_web_tools_gate_excludes_the_split_off_tasks():
    """The router attaches web search/fetch by task type. The split-off calls
    (naming, pages, participants, metacognition) never use them, and on the
    Anthropic client an attached tool also forces a cache write of the whole
    prompt that is never read back — measured at ~$0.09/pulse of pure premium.
    Pin the gate's membership so the new task types stay out of it."""
    TaskType = _router.TaskType
    gate = _router.WEB_TOOL_TASK_TYPES
    assert gate == frozenset({TaskType.CONVERSATION, TaskType.PULSE_REFLECTIVE,
                              TaskType.PULSE_ACTION})
    for tt in (TaskType.METACOGNITION, TaskType.SELF_MODEL, TaskType.CLUSTER_NAMING,
               TaskType.REGION_PAGES, TaskType.PARTICIPANT_DESCRIPTIONS):
        assert tt not in gate, f"{tt.name} would get web tools attached"


# ---------------------------------------------------------------------------
# Native Google Search on the NON-streaming path (2026-10-14). chat() gated
# web search on `provider == ANTHROPIC`, so every Gemini call through it —
# tool-continuation rounds (agency/tools/response_helper.py) and every
# action-pulse call (engine/chat_engine.py) — ran without grounding while the
# streaming first pass attached it. Web fetch stays Anthropic-only.
# ---------------------------------------------------------------------------

import contextlib


@contextlib.contextmanager
def _web_tool_stubs(search_available=True):
    """Stub the limiter + ledger modules chat() imports lazily, so the gate
    can be exercised offline; restore config and sys.modules on exit so
    nothing leaks into other tests (this file also runs without pytest)."""
    import config
    saved_cfg = (config.WEB_SEARCH_ENABLED, config.WEB_FETCH_ENABLED)
    saved_mods = {k: sys.modules.get(k) for k in
                  ("agency", "agency.web_search_limiter", "core.cost_ledger")}
    config.WEB_SEARCH_ENABLED = True
    config.WEB_FETCH_ENABLED = False  # keep the fetch gate out of the picture

    class _Limiter:
        def is_available(self): return search_available
        def get_max_for_request(self): return 5
        def get_remaining(self): return 50 if search_available else 0
        def get_usage(self): return (0 if search_available else 50, 50)
        def record_usage(self, n): pass
    wsl = types.ModuleType("agency.web_search_limiter")
    wsl.get_web_search_limiter = lambda: _Limiter()
    sys.modules.setdefault("agency", types.ModuleType("agency"))
    sys.modules["agency.web_search_limiter"] = wsl
    ledger = types.ModuleType("core.cost_ledger")
    ledger.record_llm_response = lambda *a, **k: None
    ledger.record_streaming_state = lambda *a, **k: None
    sys.modules["core.cost_ledger"] = ledger
    try:
        yield
    finally:
        config.WEB_SEARCH_ENABLED, config.WEB_FETCH_ENABLED = saved_cfg
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class _CapturingGemini:
    """Fake Gemini client recording the kwargs chat() hands it."""
    model = "gemini-3.8-flash"

    def __init__(self):
        self.calls = []

    def chat(self, **kw):
        self.calls.append(kw)
        r = types.SimpleNamespace(
            text="ok", success=True, input_tokens=1, output_tokens=1, error=None,
            error_type=None, web_searches_used=0, web_fetches_used=0, citations=[],
            stop_reason="end_turn", tool_calls=[], raw_content=[], server_tool_details=[],
            thinking_text="", cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return r


def _gemini_router():
    router = _router.LLMRouter.__new__(_router.LLMRouter)
    router._anthropic = None
    router._gemini = _CapturingGemini()
    router.primary_provider = ANTHROPIC
    return router


def test_chat_attaches_google_search_for_gemini_web_tasks():
    """Non-streaming chat() on a Gemini model must hand the client
    enable_web_search=True for every web-tool task type — the same gate the
    streaming branch applies — so tool-continuation rounds and action pulses
    ground like the first streamed pass does."""
    TaskType = _router.TaskType
    _install_user_settings("gemini-3.8-flash")
    with _web_tool_stubs(search_available=True):
        for tt in sorted(_router.WEB_TOOL_TASK_TYPES, key=lambda t: t.value):
            if tt == TaskType.PULSE_REFLECTIVE:
                continue  # fixed Claude model; never resolves to Gemini
            router = _gemini_router()
            router.chat(messages=[{"role": "user", "content": "what happened today?"}],
                        system_prompt="You are Nova.", task_type=tt, tools=[])
            [call] = router._gemini.calls
            assert call["enable_web_search"] is True, tt
            assert call["model"] == "gemini-3.8-flash"
            # No fetch knobs reach Gemini (url_context is deliberately unsupported).
            assert "enable_web_fetch" not in call


def test_chat_gemini_search_respects_budget_and_appends_notice():
    """When the daily search budget is exhausted, chat() on Gemini turns
    grounding off AND appends the unavailable notice to the system prompt,
    matching the streaming branch's behavior."""
    TaskType = _router.TaskType
    _install_user_settings("gemini-3.8-flash")
    with _web_tool_stubs(search_available=False):
        router = _gemini_router()
        router.chat(messages=[{"role": "user", "content": "hi"}],
                    system_prompt="You are Nova.", task_type=TaskType.CONVERSATION, tools=[])
    [call] = router._gemini.calls
    assert call["enable_web_search"] is False
    assert "<web_search_notice>" in call["system_prompt"]
    assert call["system_prompt"].startswith("You are Nova.")


def test_chat_no_search_for_non_web_task_on_gemini():
    """Task types outside WEB_TOOL_TASK_TYPES never get grounding, whatever
    the provider — force the Gemini provider on an extraction-class call."""
    TaskType = _router.TaskType
    _install_user_settings("gemini-3.8-flash")
    with _web_tool_stubs(search_available=True):
        router = _gemini_router()
        router.chat(messages=[{"role": "user", "content": "hi"}], system_prompt="sys",
                    task_type=TaskType.ANALYSIS, force_provider=GEMINI, tools=[])
    [call] = router._gemini.calls
    assert call["enable_web_search"] is False
    assert "<web_search_notice>" not in call["system_prompt"]
