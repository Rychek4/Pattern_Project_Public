"""
Tests for the pure Anthropic<->Gemini translation in llm/gemini_client.py.

This is the highest-risk logic in the Gemini feature: getting message, tool, or
tool-result translation wrong corrupts the multi-pass tool loop in subtle ways
that pass a one-shot smoke test but break real multi-turn use. The functions
under test are deliberately SDK-free (pure dict transforms), so they are fully
exercised here without google-genai installed or a network call.

What is NOT covered here (requires a live GEMINI_API_KEY, marked VERIFY-LIVE in
the client): the actual generate_content/stream I/O and error-class attribute
names.

The role label for function responses USED to be in that list, which is how we
shipped role "tool" — tolerated by the backends of 2026-07, rejected with a 400
by later ones. It is not an open question: `types.Content.role` is documented as
"must be either 'user' or 'model'", so it is a fixed contract and belongs in
these offline tests. See test_no_content_uses_an_unsupported_role.

Run: python -m pytest tests/test_gemini_translation.py  (or run this file directly)
"""

import importlib.util
import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GEMINI_PATH = _REPO_ROOT / "llm" / "gemini_client.py"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Stub core.logger so importing the client (plus llm.types, for the shared
# dataclasses) doesn't drag in the runtime/DB stack.
if "core" not in sys.modules:
    sys.modules["core"] = types.ModuleType("core")
_log = types.ModuleType("core.logger")
for _name in ("log_info", "log_warning", "log_error", "log_success"):
    setattr(_log, _name, lambda *a, **k: None)
sys.modules["core.logger"] = _log

_spec = importlib.util.spec_from_file_location("gemini_client_under_test", _GEMINI_PATH)
_gc = importlib.util.module_from_spec(_spec)
sys.modules["gemini_client_under_test"] = _gc
_spec.loader.exec_module(_gc)

gemini_tool_declarations = _gc.gemini_tool_declarations
gemini_contents_from_messages = _gc.gemini_contents_from_messages
build_raw_content = _gc.build_raw_content
classify_error = _gc.classify_error
get_model_effort_capabilities = _gc.get_model_effort_capabilities
caps_provenance = _gc.caps_provenance
extract_response_parts = _gc.extract_response_parts
GEMINI_DUMMY_THOUGHT_SIGNATURE = _gc.GEMINI_DUMMY_THOUGHT_SIGNATURE


# --- tool schema translation ----------------------------------------------

def test_tool_schema_is_key_rename_not_rewrite():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    decls = gemini_tool_declarations([
        {"name": "search", "description": "find things", "input_schema": schema}
    ])
    assert len(decls) == 1
    assert decls[0]["name"] == "search"
    assert decls[0]["description"] == "find things"
    # JSON Schema passed through verbatim under the Gemini key.
    assert decls[0]["parameters_json_schema"] == schema


def test_server_side_tools_dropped():
    decls = gemini_tool_declarations([
        {"name": "web_search"}, {"name": "web_fetch"},
        {"name": "read_file", "input_schema": {"type": "object"}},
    ])
    names = [d["name"] for d in decls]
    assert names == ["read_file"]


def test_no_tools_is_empty():
    assert gemini_tool_declarations(None) == []
    assert gemini_tool_declarations([]) == []


def test_native_search_entry_dropped_and_deferred_tools_emulated(monkeypatch):
    """The Anthropic tool list carries the native tool-search entry (a typed,
    schema-less server tool) and marks non-core tools defer_loading. Gemini
    never gets the native entry. With the emulation on (default), deferred
    tools are NOT declared either: the resident core ships plus the client-
    implemented `tool_search`, and a deferred tool is declared only once
    loaded (llm/tool_search_emulation.py). With the emulation off, deferred
    tools ship live as before."""
    import config
    native_search = {"name": "tool_search_tool_bm25", "type": "tool_search_tool_bm25_20251119"}
    tools = [
        native_search,
        {"name": "search_memories", "input_schema": {"type": "object"}},
        {"name": "read_file", "input_schema": {"type": "object"}, "defer_loading": True},
    ]
    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", True, raising=False)
    decls = gemini_tool_declarations(tools)
    assert [d["name"] for d in decls] == ["search_memories", "tool_search"]
    assert decls[-1]["parameters_json_schema"]["required"] == ["query"]
    assert all("defer_loading" not in d for d in decls)
    # A tool the loop loaded after a search is declared on the next pass,
    # without its marker.
    loaded = {"name": "read_file", "input_schema": {"type": "object"}, "loaded_by_search": True}
    decls = gemini_tool_declarations(tools + [loaded])
    assert [d["name"] for d in decls] == ["search_memories", "read_file", "tool_search"]
    assert all("loaded_by_search" not in d for d in decls)

    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", False, raising=False)
    decls = gemini_tool_declarations(tools)
    assert [d["name"] for d in decls] == ["search_memories", "read_file"]
    # No deferral marks at all: nothing to emulate, no search tool declared.
    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", True, raising=False)
    plain = [{"name": "search_memories", "input_schema": {"type": "object"}}]
    assert [d["name"] for d in gemini_tool_declarations(plain)] == ["search_memories"]


def test_has_deferred_tools_reads_the_marks():
    has = _gc.has_deferred_tools
    assert not has(None)
    assert not has([{"name": "a", "input_schema": {}}])
    assert has([{"name": "a", "input_schema": {}},
                {"name": "b", "input_schema": {}, "defer_loading": True}])


# --- message translation ---------------------------------------------------

def test_plain_string_roles():
    contents = gemini_contents_from_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ])
    assert contents == [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"text": "hello"}]},
    ]


def test_multimodal_user_with_image():
    contents = gemini_contents_from_messages([{
        "role": "user",
        "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
        ],
    }])
    parts = contents[0]["parts"]
    assert parts[0] == {"text": "what is this"}
    assert parts[1] == {"inline_data": {"mime_type": "image/png", "data": "AAAA"}}


def test_assistant_tool_use_becomes_function_call():
    contents = gemini_contents_from_messages([{
        "role": "assistant",
        "content": [
            {"type": "text", "text": "let me check"},
            {"type": "tool_use", "id": "gtool_0", "name": "read_file", "input": {"filename": "n.txt"}},
        ],
    }])
    assert contents[0]["role"] == "model"
    assert contents[0]["parts"][0] == {"text": "let me check"}
    # An id with no captured signature (foreign/pre-restart history) gets the
    # documented dummy so Gemini 3's strict validation is skipped, not tripped.
    assert contents[0]["parts"][1] == {
        "function_call": {"name": "read_file", "args": {"filename": "n.txt"}},
        "thought_signature": GEMINI_DUMMY_THOUGHT_SIGNATURE}


def test_tool_result_maps_id_back_to_name():
    """The crux: a tool_result carries only tool_use_id, but Gemini needs the
    function NAME. The translator must recover the name from the preceding
    tool_use block's id in the same message list."""
    messages = [
        {"role": "user", "content": "read my note"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "gtool_0", "name": "read_file", "input": {"filename": "n.txt"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_0", "content": "file body"},
        ]},
    ]
    contents = gemini_contents_from_messages(messages)
    # last content is the function response, role 'user', name recovered.
    # The role is NOT a free choice — see test_no_content_uses_an_unsupported_role.
    fr = contents[-1]
    assert fr["role"] == "user"
    assert fr["parts"][0]["function_response"]["name"] == "read_file"
    assert fr["parts"][0]["function_response"]["response"] == {"result": "file body"}


def test_no_content_uses_an_unsupported_role():
    """Every content this translator emits must carry role 'user' or 'model'.

    Regression guard for the 2026-09-02 outage: we emitted role "tool" for
    function responses. It survived a green live run in July because the
    backends then serving 3.5 Flash / 3.1 Pro accepted it, then started
    failing mid-tool-loop with:

        400 INVALID_ARGUMENT - Role 'tool' is not supported. Please use a
        valid role: SYSTEM, SYSTEM_1, USER, ASSISTANT, DEVELOPER, CONTEXT,
        USER_CONTEXT, MODEL, USER.

    google-genai documents `Content.role` as "must be either 'user' or
    'model'" and its own tool loop sends function responses as
    `Content(role="user", ...)`, so this is a contract we can assert offline
    rather than a label to rediscover against a live key. Exercised over a
    message list containing every shape the translator handles, so a new
    branch that invents a role fails here and not in production.
    """
    messages = [
        {"role": "user", "content": "plain string"},
        {"role": "assistant", "content": "plain reply"},
        {"role": "user", "content": [
            {"type": "text", "text": "look at this"},
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png", "data": "AAAA"}},
        ]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "calling a tool"},
            {"type": "tool_use", "id": "gtool_0", "name": "read_file", "input": {}},
            {"type": "tool_use", "id": "gtool_1", "name": "capture_screenshot", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_0", "content": "file body"},
            {"type": "tool_result", "tool_use_id": "gtool_1", "content": [
                {"type": "text", "text": "captured"},
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/png", "data": "BBBB"}},
            ]},
        ]},
    ]
    roles = [c["role"] for c in gemini_contents_from_messages(messages)]
    assert roles, "translator produced no contents"
    unsupported = sorted({r for r in roles if r not in ("user", "model")})
    assert not unsupported, f"unsupported Gemini content role(s): {unsupported}"


def test_tool_result_list_content_flattened():
    messages = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "gtool_0", "name": "search", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_0",
             "content": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}]},
        ]},
    ]
    contents = gemini_contents_from_messages(messages)
    assert contents[-1]["parts"][0]["function_response"]["response"] == {"result": "line1\nline2"}


def test_tool_result_images_ride_as_labeled_user_parts():
    """Images in tool_result content (screenshots/webcam) can't ride inside
    the JSON function_response — they follow it as a labeled user turn."""
    messages = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "gtool_0", "name": "capture_screenshot", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_0", "content": [
                {"type": "text", "text": "screenshot captured"},
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/png", "data": "AAAA"}},
            ]},
        ]},
    ]
    contents = gemini_contents_from_messages(messages)
    fr = contents[-2]
    assert fr["role"] == "user"
    assert fr["parts"][0]["function_response"]["response"] == {"result": "screenshot captured"}
    img_turn = contents[-1]
    assert img_turn["role"] == "user"
    assert img_turn["parts"][0] == {
        "text": "[image attached from capture_screenshot tool result]"}
    assert img_turn["parts"][1] == {
        "inline_data": {"mime_type": "image/png", "data": "AAAA"}}


def test_tool_result_multiple_images_each_labeled():
    messages = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "gtool_0", "name": "webcam", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_0", "content": [
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/jpeg", "data": "AA"}},
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/jpeg", "data": "BB"}},
            ]}]},
    ]
    contents = gemini_contents_from_messages(messages)
    img_turn = contents[-1]
    assert img_turn["role"] == "user"
    # label, image, label, image
    assert [("text" in p, "inline_data" in p) for p in img_turn["parts"]] == [
        (True, False), (False, True), (True, False), (False, True)]
    assert img_turn["parts"][1]["inline_data"]["data"] == "AA"
    assert img_turn["parts"][3]["inline_data"]["data"] == "BB"
    # Image-only result still emits a (text-empty) function_response.
    fr = contents[-2]["parts"][0]["function_response"]
    assert fr["name"] == "webcam" and fr["response"] == {"result": ""}


# --- outbound block building ----------------------------------------------

def test_build_raw_content_synthesizes_ids_and_toolcalls():
    raw, calls = build_raw_content("thinking out loud", [
        ("read_file", {"filename": "a.txt"}),
        ("search", {"q": "x"}),
    ])
    assert raw[0] == {"type": "text", "text": "thinking out loud"}
    # IDs are opaque but must be gtool_-prefixed (never colliding with the
    # srvtoolu_ server-tool namespace), distinct, and identical between the
    # raw_content block and its ToolCall twin.
    assert [b["type"] for b in raw[1:]] == ["tool_use", "tool_use"]
    assert [c.name for c in calls] == ["read_file", "search"]
    assert calls[0].input == {"filename": "a.txt"}
    ids = [c.id for c in calls]
    assert all(i.startswith("gtool_") for i in ids)
    assert len(set(ids)) == 2
    assert [b["id"] for b in raw[1:]] == ids


def test_build_raw_content_ids_unique_across_passes():
    """Multi-pass safety: IDs from SUCCESSIVE calls (continuation passes) must
    never collide — the whole message list can contain all of them at once, and
    tool_result -> tool_use correlation is by ID."""
    _, calls_pass1 = build_raw_content("", [("read_file", {}), ("search", {})])
    _, calls_pass2 = build_raw_content("", [("read_file", {}), ("search", {})])
    all_ids = [c.id for c in calls_pass1 + calls_pass2]
    assert len(set(all_ids)) == len(all_ids), f"duplicate synthesized IDs: {all_ids}"


def test_build_raw_content_text_only():
    raw, calls = build_raw_content("just text", [])
    assert raw == [{"type": "text", "text": "just text"}]
    assert calls == []


def test_round_trip_outbound_then_inbound():
    """A Gemini response's tool calls become Anthropic raw_content; replaying
    that raw_content + a tool_result back through inbound translation must
    reproduce a function_call whose name matches the function_response name.
    This is exactly what the multi-pass tool loop does each continuation."""
    raw, calls = build_raw_content("", [("read_file", {"filename": "n.txt"})])
    tuid = calls[0].id
    messages = [
        {"role": "assistant", "content": raw},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tuid, "content": "ok"}]},
    ]
    contents = gemini_contents_from_messages(messages)
    call_name = contents[0]["parts"][0]["function_call"]["name"]
    resp_name = contents[-1]["parts"][0]["function_response"]["name"]
    assert call_name == resp_name == "read_file"


# --- thought signatures (Gemini 3 strict validation; live-found 2026-07) ----

def _fake_part(text=None, thought=False, function_call=None, thought_signature=None):
    return types.SimpleNamespace(text=text, thought=thought,
                                 function_call=function_call,
                                 thought_signature=thought_signature)


def _fake_resp(parts):
    content = types.SimpleNamespace(parts=parts)
    return types.SimpleNamespace(candidates=[types.SimpleNamespace(content=content)])


def test_extract_parts_text_thinking_calls_and_signature():
    """Parts walk: answer text and thought-summary text separated, function
    calls carry their per-part thought_signature (bytes -> base64 str)."""
    fc = types.SimpleNamespace(name="read_file", args={"filename": "n.txt"})
    resp = _fake_resp([
        _fake_part(text="internal", thought=True),         # -> thinking
        _fake_part(text="on it"),
        _fake_part(function_call=fc, thought_signature=b"\x01\x02"),
    ])
    text, thinking, calls = extract_response_parts(resp)
    assert text == "on it"
    assert thinking == "internal"
    assert calls == [("read_file", {"filename": "n.txt"},
                      __import__("base64").b64encode(b"\x01\x02").decode("ascii"),
                      None)]


def test_extract_parts_falls_back_to_accessors():
    """No candidates shape (older fakes / defensive) -> .text/.function_calls,
    signatures and thoughts unavailable."""
    fc = types.SimpleNamespace(name="search", args={"q": "x"})
    resp = types.SimpleNamespace(candidates=[], text="hi", function_calls=[fc])
    text, thinking, calls = extract_response_parts(resp)
    assert text == "hi"
    assert thinking == ""
    assert calls == [("search", {"q": "x"}, None, None)]


def test_signature_survives_the_replay_round_trip():
    """The signature captured with a function call must come back on the SAME
    function_call part when the raw_content history is replayed — this is the
    exact 400 the live smoke test hit."""
    raw, calls = build_raw_content("", [("read_file", {"filename": "n.txt"}, "sig-abc")])
    contents = gemini_contents_from_messages([{"role": "assistant", "content": raw}])
    part = contents[0]["parts"][0]
    assert part["function_call"]["name"] == "read_file"
    assert part["thought_signature"] == "sig-abc"


def test_every_selectable_gemini_model_has_its_own_caps_entry():
    """A selectable Gemini model must never fall through to the default caps.

    Falling through is silent and total: the effort dropdown disables itself
    and thinking_config is dropped from every request, with no error anywhere.
    A model that genuinely has no effort control still gets its own entry (with
    empty effort_levels) so the decision is visible in the table rather than
    implied by absence.

    Needs no API key — this is the half of the provenance guard that runs on
    every commit. The other half (has the ladder actually been probed?) can
    only be answered by check_gemini.py against a real key.
    """
    import config
    selectable = [m["id"] for m in config.SELECTABLE_MODELS
                  if m["id"].startswith("gemini-")]
    assert selectable, "no selectable Gemini models — did the config move?"
    missing = [m for m in selectable if not caps_provenance(m)[0]]
    assert not missing, (
        f"selectable Gemini model(s) with no _GEMINI_CAPS entry: {missing}. "
        f"Add an explicit entry (empty effort_levels if the model has no "
        f"effort control) — do not let it fall through to the defaults.")


def test_caps_provenance_reports_the_three_states():
    """caps_provenance distinguishes 'forgot the entry' from 'never probed'
    from 'probed green' — the smoke test's gate depends on that distinction."""
    # Unknown model: no entry at all.
    assert caps_provenance("gemini-does-not-exist-99") == (False, None)
    # Every shipped entry reports as present, with a verified value that is
    # either None (unprobed) or a date string — never something truthy-but-junk.
    for model, caps in _gc._GEMINI_CAPS.items():
        has_entry, verified = caps_provenance(model)
        assert has_entry, model
        assert verified is None or isinstance(verified, str) and verified, (
            f"{model}: 'verified' must be None or a date string, got {verified!r}")


def test_effort_level_for_request_reports_what_is_sent():
    """The level Nova's prompt reports for a Gemini model, in the UI
    vocabulary. It must be the level thinking_level_for_effort translates:
    an unoffered level falls to the model DEFAULT (not the nearest lower
    one, which is the Claude rule), and a model with no mapping reports None."""
    f = _gc.effort_level_for_request
    assert f("gemini-4-argon", "high") == "high"
    assert f("gemini-4-argon", "xhigh") == "medium"   # Argon's default, not "high"
    assert f("gemini-4-argon", None) == "medium"
    assert f("gemini-4-hydrogen", "xhigh") == "xhigh"
    assert f("gemini-4-neon", "xhigh") == "xhigh"
    assert f("gemini-4-neon", None) == "high"
    assert f("gemini-unknown-99", "high") is None
    # Same answer as the wire translation, for every row and level.
    for model, caps in _gc._GEMINI_CAPS.items():
        for effort in (None, "low", "medium", "high", "xhigh", "max", "garbage"):
            level = f(model, effort)
            assert _gc.thinking_level_for_effort(caps, effort) == \
                caps["thinking_levels"].get(level), (model, effort)


def test_thinking_level_for_effort_mapping():
    """Effort -> thinking_level translation (parity Phase 1). Empty mapping
    (the shipped default until live-probed) must always answer None; a mapped
    table clamps unknown/unset effort to the model default; a default with no
    mapping fails cheap (omit thinking_config)."""
    f = _gc.thinking_level_for_effort
    # Unprobed models (default caps): nothing mapped -> never send
    # thinking_config, for any effort.
    for effort in (None, "low", "high", "max", "garbage"):
        assert f(_gc._GEMINI_DEFAULT_CAPS, effort) is None, effort
    # A live-verified mapping translates directly and clamps to the default.
    caps = {"effort_default": "high",
            "thinking_levels": {"low": "low", "high": "high"}}
    assert f(caps, "low") == "low"
    assert f(caps, "high") == "high"
    assert f(caps, None) == "high"        # unset -> default
    assert f(caps, "medium") == "high"    # unmapped -> default
    assert f(caps, "garbage") == "high"   # unrecognized -> default
    # Default itself unmapped -> None (fail cheap, omit).
    assert f({"effort_default": "high", "thinking_levels": {"low": "low"}},
             "medium") is None


def test_advertised_effort_levels_all_have_thinking_mappings():
    """Caps-table invariant: every effort level ADVERTISED to the UI must have
    a thinking_levels mapping — advertising a level we would silently drop (or
    worse, send unverified) is the bug class live verification exists for."""
    for model, caps in _gc._GEMINI_CAPS.items():
        for level in caps.get("effort_levels", ()):
            assert level in (caps.get("thinking_levels") or {}), (
                f"{model}: advertised effort {level!r} has no thinking mapping")


def test_malformed_function_call_classified_retryable():
    """An HTTP-200 empty candidate with finish_reason=MALFORMED_FUNCTION_CALL
    (live-seen on Pro, intermittent) must classify as server_error so
    retry/failover engages — never as a silent empty success. Other empty
    shapes stay unclassified (log-only)."""
    f = _gc.empty_response_error_type
    def _resp(reason):
        return types.SimpleNamespace(candidates=[types.SimpleNamespace(
            content=None, finish_reason=reason)])
    assert f(_resp("MALFORMED_FUNCTION_CALL")) == "server_error"
    assert f(_resp("STOP")) is None
    assert f(types.SimpleNamespace(candidates=[])) is None


def test_chat_stream_malformed_call_yields_error_state():
    """A stream whose only chunk is an empty MALFORMED_FUNCTION_CALL candidate
    must end in a terminal error state (stop_reason='error', server_error) so
    the router's stream failover takes over."""
    content = types.SimpleNamespace(parts=[])
    chunk = types.SimpleNamespace(
        candidates=[types.SimpleNamespace(content=content,
                                          finish_reason="MALFORMED_FUNCTION_CALL")],
        prompt_feedback=None, usage_metadata=None)
    client = _streaming_client([chunk])
    out = list(client.chat_stream(messages=[{"role": "user", "content": "hi"}]))
    final = out[-1][1]
    assert final.stop_reason == "error"
    assert final._error_type == "server_error"


def test_describe_empty_response_inventories_parts():
    """The empty-response diagnostic must name the finish reason and classify
    each part (thought/text/function_call/empty) without dumping content."""
    describe = _gc.describe_empty_response
    resp = _fake_resp([
        _fake_part(text="reasoning...", thought=True),
        _fake_part(),  # no text, no call, not thought
    ])
    resp.candidates[0].finish_reason = "STOP"
    assert describe(resp) == "finish_reason=STOP, parts=[thought, empty]"
    # Degenerate shapes stay describable, never raise.
    assert describe(types.SimpleNamespace(candidates=[])) == "no candidates"
    bare = types.SimpleNamespace(
        candidates=[types.SimpleNamespace(content=None, finish_reason=None)])
    assert describe(bare) == "finish_reason=?, no parts"


def test_signatureless_calls_replay_with_dummy():
    """2-tuple calls (no signature captured) and foreign IDs replay with the
    documented dummy value instead of omitting the field (omission 400s)."""
    raw, _ = build_raw_content("", [("search", {"q": "x"})])
    contents = gemini_contents_from_messages([{"role": "assistant", "content": raw}])
    assert contents[0]["parts"][0]["thought_signature"] == GEMINI_DUMMY_THOUGHT_SIGNATURE


# --- streaming state machine (offline, SDK stubbed) -------------------------

def _install_google_stub():
    """Stub the google.genai module surface GeminiClient touches, so the full
    chat_stream state machine runs offline. The config types are passthrough
    kwargs-holders; the network client itself is injected per-test."""
    class _Passthrough:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    g = types.ModuleType("google")
    genai = types.ModuleType("google.genai")
    gtypes = types.ModuleType("google.genai.types")
    gtypes.Tool = _Passthrough
    gtypes.FunctionDeclaration = _Passthrough
    gtypes.GenerateContentConfig = _Passthrough
    gtypes.ThinkingConfig = _Passthrough
    gtypes.GoogleSearch = _Passthrough
    gtypes.ToolConfig = _Passthrough
    gtypes.AutomaticFunctionCallingConfig = _Passthrough
    gtypes.HttpOptions = _Passthrough
    gtypes.HttpRetryOptions = _Passthrough
    genai.types = gtypes
    genai.Client = _Passthrough
    g.genai = genai
    sys.modules["google"] = g
    sys.modules["google.genai"] = genai
    sys.modules["google.genai.types"] = gtypes


def _chunk(text=None, function_calls=None, usage=None):
    return types.SimpleNamespace(
        text=text, function_calls=function_calls,
        candidates=[], prompt_feedback=None, usage_metadata=usage)


def _streaming_client(chunks):
    """A GeminiClient whose SDK client replays the given chunks."""
    _install_google_stub()
    client = _gc.GeminiClient(api_key="test-key")
    client._client = types.SimpleNamespace(models=types.SimpleNamespace(
        generate_content_stream=lambda **kw: iter(chunks)))
    return client


def test_chat_stream_relays_text_and_reads_usage():
    """Streamed text chunks pass through, and cumulative usage_metadata (often
    only on the final chunk) lands on the terminal state — not 0/0."""
    usage = types.SimpleNamespace(prompt_token_count=10, candidates_token_count=5,
                                  cached_content_token_count=7)
    client = _streaming_client([
        _chunk(text="Hel"), _chunk(text="lo"), _chunk(usage=usage)])
    out = list(client.chat_stream(messages=[{"role": "user", "content": "hi"}]))
    texts = [c for c, _ in out if c]
    final = out[-1][1]
    assert texts == ["Hel", "lo"]
    assert final.stop_reason == "end_turn"
    assert final.text == "Hello"
    # prompt_token_count (10) INCLUDES the 7 cached tokens; input_tokens is
    # the uncached remainder, per the router/ledger convention (parity Phase 4).
    assert (final.input_tokens, final.output_tokens) == (3, 5)
    assert final.cache_read_input_tokens == 7


def test_split_usage_subtracts_cached_from_prompt():
    """Gemini's prompt_token_count includes cached tokens; the split hands
    back the uncached remainder so full prompt = input + cache_read, the same
    identity the Anthropic path and the cost ledger already assume."""
    usage = types.SimpleNamespace(prompt_token_count=10, candidates_token_count=5,
                                  cached_content_token_count=7)
    assert _gc.split_usage(usage) == (3, 5, 7)
    assert _gc.split_usage(None) == (0, 0, 0)
    # Partial/odd shapes never go negative or raise.
    assert _gc.split_usage(types.SimpleNamespace(prompt_token_count=None)) == (0, 0, 0)
    assert _gc.split_usage(types.SimpleNamespace(
        prompt_token_count=4, cached_content_token_count=9)) == (0, 0, 9)


def test_chat_reports_uncached_input_and_cache_read():
    """Non-streaming chat() applies the same split as the stream path."""
    _install_google_stub()
    resp = _fake_resp([_fake_part(text="ok")])
    resp.usage_metadata = types.SimpleNamespace(
        prompt_token_count=10, candidates_token_count=2, cached_content_token_count=7)
    resp.prompt_feedback = None
    client = _gc.GeminiClient(api_key="test-key")
    client._client = types.SimpleNamespace(models=types.SimpleNamespace(
        generate_content=lambda **kw: resp))
    out = client.chat(messages=[{"role": "user", "content": "hi"}])
    assert out.success and out.text == "ok"
    assert (out.input_tokens, out.output_tokens, out.cache_read_input_tokens) == (3, 2, 7)


def test_cache_ratio_line_is_shared_and_handles_zero():
    """One formatter for both providers' [Cache] lines: ratio is
    read / (read + wrote + uncached), and an all-zero request formats as 0%
    instead of dividing by zero."""
    from llm.types import cache_ratio_line
    assert cache_ratio_line(2000, 6000, 2000) == (
        "read 6000 / wrote 2000 / uncached 2000 — 60% of prompt served from cache")
    assert cache_ratio_line(0, 0, 0).endswith("0% of prompt served from cache")
    assert cache_ratio_line(None, None, None).startswith("read 0 / wrote 0 / uncached 0")


def test_gemini_logs_cache_line_even_on_zero_hits(monkeypatch):
    """The Gemini [Cache] line fires on every request with input, including a
    0% hit — a miss must be visible, not silent (the reason the earlier
    hit-only log made Phase 4 unmeasurable)."""
    lines = []
    monkeypatch.setattr(_gc, "log_info", lambda msg, **kw: lines.append((kw.get("prefix"), msg)))
    _gc.log_cache_ratio(8000, 0)
    _gc.log_cache_ratio(0, 0)  # nothing at all -> no line
    assert lines == [("[Cache]", "Gemini implicit: read 0 / wrote 0 / uncached 8000 "
                                 "— 0% of prompt served from cache")]


def test_chat_stream_tool_only_terminal_state():
    """A tool-calls-only stream (no text) ends with stop_reason='tool_use' and
    Anthropic-shaped raw_content carrying a unique synthesized ID."""
    fc = types.SimpleNamespace(name="read_file", args={"filename": "n.txt"})
    client = _streaming_client([_chunk(function_calls=[fc])])
    out = list(client.chat_stream(messages=[{"role": "user", "content": "read it"}]))
    final = out[-1][1]
    assert final.stop_reason == "tool_use"
    assert len(final.tool_calls) == 1
    assert final.tool_calls[0].name == "read_file"
    assert final.tool_calls[0].id.startswith("gtool_")
    assert final.raw_content[-1]["type"] == "tool_use"
    assert final.raw_content[-1]["id"] == final.tool_calls[0].id


# --- error classification & caps ------------------------------------------

def test_classify_error_by_status_code():
    class E(Exception):
        def __init__(self, code):
            self.code = code
            super().__init__(f"http {code}")
    assert classify_error(E(429)) == "rate_limited"
    assert classify_error(E(503)) == "server_error"
    assert classify_error(E(401)) == "auth_error"
    # Live-found 2026-07: 400/404 previously fell through to "server_error",
    # making a real break and a wrong model ID both look transient.
    assert classify_error(E(400)) == "invalid_request"
    assert classify_error(E(404)) == "not_found"


def test_classify_error_by_message():
    assert classify_error(Exception("Invalid API key provided")) == "auth_error"
    assert classify_error(Exception("RESOURCE_EXHAUSTED: quota")) == "rate_limited"
    assert classify_error(Exception("model is overloaded")) == "overloaded"
    assert classify_error(Exception("something weird")) == "server_error"


def test_strip_cache_markers_removes_breakpoint():
    """The Anthropic cache-breakpoint marker must not leak into Gemini's system
    instruction, and the blank lines it leaves must be collapsed."""
    strip = _gc.strip_cache_markers
    sp = "You are Nova.\n\n<!-- cache-breakpoint -->\n\nBe helpful."
    out = strip(sp)
    assert "cache-breakpoint" not in out
    assert "<!--" not in out
    assert "\n\n\n" not in out
    assert out == "You are Nova.\n\nBe helpful."
    # No marker present -> unchanged; None/empty -> passthrough.
    assert strip("plain prompt") == "plain prompt"
    assert strip(None) is None
    assert strip("") == ""


def test_compose_system_instruction_appends_web_notice():
    """#2: Gemini's system instruction must carry the web-tools notice matching
    what the request actually has, with the cache marker already stripped."""
    compose = _gc.compose_system_instruction
    out = compose("You are Nova.\n\n<!-- cache-breakpoint -->\n\nBe helpful.")
    assert "cache-breakpoint" not in out
    assert "delegate_task" in out
    assert "web search and web fetch are not available" in out.lower()
    # Even with no base prompt, the notice is present.
    assert "delegate_task" in compose(None)
    assert "delegate_task" in compose("")
    # Native grounding attached -> the no-web claim would be FALSE; the notice
    # flips to search-enabled (fetch still routes through delegate_task).
    grounded = compose("You are Nova.", native_search=True)
    assert "not available on this model" not in grounded
    assert "google search grounding is enabled" in grounded.lower()
    assert "delegate_task" in grounded  # URL fetching still delegated


def test_compose_system_instruction_tool_loading_notice_tracks_deferral(monkeypatch):
    """When the tool list was shaped for tool search, the prompt's
    <discoverable_tools> block says tools are hidden; on Gemini they are all
    live, so the instruction must say so. With no deferral there is no claim
    to correct, and the notice stays out."""
    compose = _gc.compose_system_instruction
    plain = compose("You are Nova.")
    assert "tool_loading_notice" not in plain
    deferred = compose("You are Nova.", tools_deferred=True)
    assert deferred.startswith("You are Nova.")
    assert "tool_loading_notice" in deferred
    assert "every tool is loaded directly" in deferred.lower()
    # The caller passes tools_deferred only when the block is actually false
    # here: deferral marks present AND no emulated search to honor them.
    import config
    marked = [{"name": "a", "input_schema": {}}, {"name": "b", "input_schema": {}, "defer_loading": True}]
    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", True, raising=False)
    assert not (_gc.has_deferred_tools(marked) and not _gc.tool_search_emulated(marked))
    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", False, raising=False)
    assert _gc.has_deferred_tools(marked) and not _gc.tool_search_emulated(marked)
    # Web notice still present alongside it, in the same request.
    assert "web_tools_notice" in deferred
    # No base prompt: notices alone, no leading separator.
    bare = compose(None, tools_deferred=True)
    assert bare.startswith("<web_tools_notice>")
    assert "tool_loading_notice" in bare


def test_extract_grounding_maps_citations_and_usage():
    """grounding_metadata -> (searches_used, WebSearchCitation list,
    server_tool_details) in the Anthropic-path shapes the router/UI consume.
    cited_text prefers segment.text, falls back to index-slicing the reply."""
    seg_with_text = types.SimpleNamespace(text="Paris is the capital.",
                                          start_index=None, end_index=None)
    seg_indices_only = types.SimpleNamespace(text=None, start_index=0, end_index=5)
    gm = types.SimpleNamespace(
        web_search_queries=["capital of france", "france facts"],
        grounding_chunks=[
            types.SimpleNamespace(web=types.SimpleNamespace(
                title="Wikipedia", uri="https://en.wikipedia.org/wiki/Paris")),
            types.SimpleNamespace(web=types.SimpleNamespace(
                title="Britannica", uri="https://britannica.com/paris")),
        ],
        grounding_supports=[
            types.SimpleNamespace(segment=seg_with_text, grounding_chunk_indices=[0]),
            types.SimpleNamespace(segment=seg_indices_only, grounding_chunk_indices=[1]),
        ],
    )
    resp = types.SimpleNamespace(candidates=[types.SimpleNamespace(
        content=None, grounding_metadata=gm)])
    used, citations, details = _gc.extract_grounding(resp, full_text="Paris rocks")
    assert used == 2  # one per executed query
    assert [c.url for c in citations] == [
        "https://en.wikipedia.org/wiki/Paris", "https://britannica.com/paris"]
    assert citations[0].title == "Wikipedia"
    assert citations[0].cited_text == "Paris is the capital."
    assert citations[1].cited_text == "Paris"  # sliced full_text[0:5]
    assert details == [{"name": "web_search", "input": {"query": "capital of france"}},
                       {"name": "web_search", "input": {"query": "france facts"}}]


def test_extract_grounding_absent_and_chunks_only():
    """No metadata -> zeros; chunks without queries still count one search."""
    plain = types.SimpleNamespace(candidates=[types.SimpleNamespace(
        content=None, grounding_metadata=None)])
    assert _gc.extract_grounding(plain) == (0, [], [])
    gm = types.SimpleNamespace(
        web_search_queries=[],
        grounding_chunks=[types.SimpleNamespace(web=types.SimpleNamespace(
            title="T", uri="https://u.example"))],
        grounding_supports=[],
    )
    resp = types.SimpleNamespace(candidates=[types.SimpleNamespace(
        content=None, grounding_metadata=gm)])
    used, citations, details = _gc.extract_grounding(resp)
    assert used == 1 and len(citations) == 1
    assert details == [{"name": "web_search", "input": {}}]


def test_mixed_tools_request_shape():
    """Live-found 2026-07-02: google_search + function declarations 400s
    unless tool_config.include_server_side_tool_invocations is set. Pin the
    request shape: both tools present, the opt-in flag set, and the SDK's
    automatic function calling disabled (we drive the loop ourselves)."""
    _install_google_stub()
    captured = {}

    def _capture(**kw):
        captured.update(kw)
        return iter([])

    client = _gc.GeminiClient(api_key="test-key")
    client._client = types.SimpleNamespace(models=types.SimpleNamespace(
        generate_content_stream=_capture))
    list(client.chat_stream(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"name": "t", "description": "d",
                "input_schema": {"type": "object", "properties": {}}}],
        enable_web_search=True,
    ))
    cfg = captured["config"]
    assert len(cfg.tools) == 2
    assert hasattr(cfg.tools[0], "function_declarations")
    assert hasattr(cfg.tools[1], "google_search")
    assert cfg.tool_config.include_server_side_tool_invocations is True
    assert cfg.automatic_function_calling.disable is True
    # Without native search: no google_search tool and no tool_config opt-in.
    captured.clear()
    list(client.chat_stream(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"name": "t", "description": "d",
                "input_schema": {"type": "object", "properties": {}}}],
    ))
    cfg = captured["config"]
    assert len(cfg.tools) == 1
    assert not hasattr(cfg, "tool_config")


def test_chat_stream_collects_grounding_from_chunks():
    """A streamed grounded reply: the terminal state carries searches_used,
    citations, and server_tool_details read from the metadata-bearing chunk."""
    gm = types.SimpleNamespace(
        web_search_queries=["weather nyc"],
        grounding_chunks=[types.SimpleNamespace(web=types.SimpleNamespace(
            title="Weather.gov", uri="https://weather.gov/nyc"))],
        grounding_supports=[],
    )
    text_part = _fake_part(text="Sunny, 25C")
    grounded_chunk = types.SimpleNamespace(
        candidates=[types.SimpleNamespace(
            content=types.SimpleNamespace(parts=[text_part]),
            finish_reason=None, grounding_metadata=gm)],
        prompt_feedback=None, usage_metadata=None)
    client = _streaming_client([grounded_chunk])
    out = list(client.chat_stream(messages=[{"role": "user", "content": "weather?"}]))
    final = out[-1][1]
    assert final.text == "Sunny, 25C"
    assert final.web_searches_used == 1
    assert final.citations[0].url == "https://weather.gov/nyc"
    assert final.server_tool_details == [
        {"name": "web_search", "input": {"query": "weather nyc"}}]


def test_safety_block_reason_prompt_blocked():
    """#8: a prompt-level block is detected."""
    resp = types.SimpleNamespace(
        prompt_feedback=types.SimpleNamespace(block_reason="SAFETY"),
        candidates=[])
    assert _gc.safety_block_reason(resp) is not None
    assert "prompt blocked" in _gc.safety_block_reason(resp)


def test_safety_block_reason_output_blocked_enum_and_string():
    """#8: a candidate finish_reason of SAFETY is detected whether it's an enum
    (has .name) or a bare string."""
    enum_like = types.SimpleNamespace(name="SAFETY")
    resp_enum = types.SimpleNamespace(
        prompt_feedback=None,
        candidates=[types.SimpleNamespace(finish_reason=enum_like)])
    resp_str = types.SimpleNamespace(
        prompt_feedback=None,
        candidates=[types.SimpleNamespace(finish_reason="PROHIBITED_CONTENT")])
    assert "output blocked" in _gc.safety_block_reason(resp_enum)
    assert "output blocked" in _gc.safety_block_reason(resp_str)


def test_safety_block_reason_none_on_normal_stop():
    """A normal completion (STOP) or missing fields is NOT a safety block."""
    ok = types.SimpleNamespace(
        prompt_feedback=None,
        candidates=[types.SimpleNamespace(finish_reason="STOP")])
    assert _gc.safety_block_reason(ok) is None
    assert _gc.safety_block_reason(types.SimpleNamespace()) is None


def test_gemini_caps_advertise_probed_levels():
    """The two 3.x models advertise exactly the probe-verified levels
    (low/medium/high; Minimal is Pro-rejected so unmapped everywhere).
    Unknown Gemini models stay effort-less until probed (dropdown disables)."""
    for model in ("gemini-3.8-flash", "gemini-3.1-pro-preview"):
        caps = get_model_effort_capabilities(model)
        assert caps["effort_levels"] == ["low", "medium", "high"], model
        assert caps["effort_default"] == "high", model
    assert get_model_effort_capabilities("gemini-future")["effort_levels"] == []


def test_gemini_4_argon_caps_follow_the_cookbook():
    """Gemini 4 Argon advertises the ladder the official cookbook documents for
    it (low / medium / high, no minimal) with the API's own "medium" default —
    not Gemini 3's "high". The ladder was probe-verified against our key on
    2026-10-14 (Minimal rejected, as documented), so the row carries a date
    stamp and the provenance gate passes on it."""
    caps = get_model_effort_capabilities("gemini-4-argon")
    assert caps["effort_levels"] == ["low", "medium", "high"]
    assert caps["effort_default"] == "medium"
    assert "minimal" not in _gc._GEMINI_CAPS["gemini-4-argon"]["thinking_levels"]
    has_entry, verified = caps_provenance("gemini-4-argon")
    assert has_entry
    assert isinstance(verified, str) and verified, "Argon's ladder was probed; keep the stamp"
    # Unset effort sends the model default, never nothing.
    assert _gc.thinking_level_for_effort(_gc._GEMINI_CAPS["gemini-4-argon"], None) == "Medium"


def test_gemini_4_hydrogen_caps_follow_the_cookbook():
    """Gemini 4 Hydrogen advertises the ladder the official cookbook documents
    for it: low / medium / high / xhigh (xhigh is Hydrogen-only, no minimal),
    with the API's own "high" default. xhigh is sent as the wire enum "XHIGH"
    so the request is the same whether or not the installed SDK's
    ThinkingLevel knows the member (an unknown level is passed through
    verbatim, not upper-cased)."""
    caps = get_model_effort_capabilities("gemini-4-hydrogen")
    assert caps["effort_levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["effort_default"] == "high"
    row = _gc._GEMINI_CAPS["gemini-4-hydrogen"]
    assert "minimal" not in row["thinking_levels"]
    assert set(row["effort_levels"]) == set(row["thinking_levels"])
    assert _gc.thinking_level_for_effort(row, "xhigh") == "XHIGH"
    assert _gc.thinking_level_for_effort(row, None) == "High"
    # A Claude-only level carried over in a persisted setting clamps to the default.
    assert _gc.thinking_level_for_effort(row, "max") == "High"
    # Its own entry, so the effort dial never silently disables. The stamp may
    # be None (unprobed, as added) or a date once the probe has run — but never
    # anything else, and never inherited from Argon's row.
    has_entry, verified = caps_provenance("gemini-4-hydrogen")
    assert has_entry
    assert verified is None or (isinstance(verified, str) and verified)
    assert row is not _gc._GEMINI_CAPS["gemini-4-argon"]


def test_gemini_4_neon_caps_follow_the_developer_guide():
    """Gemini 4 Neon advertises the ladder Google's developer guide documents
    for it, the same shape as Hydrogen's: low / medium / high / xhigh (no
    minimal) with the API's own "high" default, and xhigh sent as the wire
    enum "XHIGH"."""
    caps = get_model_effort_capabilities("gemini-4-neon")
    assert caps["effort_levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["effort_default"] == "high"
    row = _gc._GEMINI_CAPS["gemini-4-neon"]
    assert "minimal" not in row["thinking_levels"]
    assert set(row["effort_levels"]) == set(row["thinking_levels"])
    assert _gc.thinking_level_for_effort(row, "xhigh") == "XHIGH"
    assert _gc.thinking_level_for_effort(row, None) == "High"
    # A Claude-only level carried over in a persisted setting clamps to the default.
    assert _gc.thinking_level_for_effort(row, "max") == "High"
    # Its own entry and its own stamp: the date its ladder was probed
    # by its own probe, never borrowed from Hydrogen's row.
    has_entry, verified = caps_provenance("gemini-4-neon")
    assert has_entry
    assert isinstance(verified, str) and verified
    assert row is not _gc._GEMINI_CAPS["gemini-4-hydrogen"]


def test_xhigh_stays_on_the_rows_documented_for_it():
    """Only Hydrogen and Neon map xhigh: Google documents it for those two
    alone, and an unaccepted thinking_level is a non-failover 400. On failover
    (Hydrogen -> 3.8 Flash, Neon -> 3.1 Pro) an xhigh selection clamps to the
    target's default."""
    xhigh_models = {"gemini-4-hydrogen", "gemini-4-neon"}
    for model, row in _gc._GEMINI_CAPS.items():
        if model not in xhigh_models:
            assert "xhigh" not in row["effort_levels"], model
            assert "xhigh" not in row["thinking_levels"], model
    assert _gc.thinking_level_for_effort(_gc._GEMINI_CAPS["gemini-3.8-flash"], "xhigh") == "High"
    assert _gc.thinking_level_for_effort(_gc._GEMINI_CAPS["gemini-3.1-pro-preview"], "xhigh") == "High"


def test_chat_stream_thinking_phase_and_accumulation():
    """Thought-summary chunks accumulate into thinking_text (never into the
    user-facing text), surface the THINKING phase before any answer text, and
    the phase returns to RESPONDING when real text arrives."""
    def _cand_chunk(parts):
        content = types.SimpleNamespace(parts=parts)
        return types.SimpleNamespace(
            candidates=[types.SimpleNamespace(content=content, finish_reason=None)],
            prompt_feedback=None, usage_metadata=None)

    client = _streaming_client([
        _cand_chunk([_fake_part(text="hmm, ", thought=True)]),
        _cand_chunk([_fake_part(text="tricky", thought=True)]),
        _cand_chunk([_fake_part(text="Answer!")]),
    ])
    # The yields share ONE mutable StreamingState, so capture the phase at
    # yield time — inspecting it afterwards only shows the terminal phase.
    seen = []
    final = None
    for c, s in client.chat_stream(messages=[{"role": "user", "content": "hi"}]):
        seen.append((c, s.phase))
        final = s
    assert final.thinking_text == "hmm, tricky"
    assert final.text == "Answer!"
    # First yield is the empty THINKING phase-change signal, then the text.
    assert seen[0] == ("", _gc.StreamPhase.THINKING)
    assert ("Answer!", _gc.StreamPhase.RESPONDING) in seen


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


# --- cookbook alignment (google-gemini/cookbook, checked 2026-09-03) --------

def test_temperature_none_is_omitted_from_request():
    """Gemini 3 migration guidance (cookbook Get_started.ipynb): drop explicit
    temperature and use the model default. None must leave the field out of
    the GenerateContentConfig entirely; a float still passes through."""
    _install_google_stub()
    captured = {}

    def _capture(**kw):
        captured.update(kw)
        return iter([])

    client = _gc.GeminiClient(api_key="test-key")
    client._client = types.SimpleNamespace(models=types.SimpleNamespace(
        generate_content_stream=_capture))
    list(client.chat_stream(messages=[{"role": "user", "content": "hi"}],
                            temperature=None))
    assert not hasattr(captured["config"], "temperature")
    captured.clear()
    list(client.chat_stream(messages=[{"role": "user", "content": "hi"}],
                            temperature=0.2))
    assert captured["config"].temperature == 0.2


def test_sdk_client_gets_cookbook_retry_options():
    """The SDK client is built with HttpRetryOptions on the cookbook's
    transient status list (Error_handling.ipynb) so 429/5xx blips retry
    in-process before the router's model failover has to step in."""
    _install_google_stub()
    client = _gc.GeminiClient(api_key="test-key")
    sdk = client._get_client()
    retry = sdk.http_options.retry_options
    assert retry.attempts == _gc.GEMINI_HTTP_RETRY_ATTEMPTS >= 2
    assert set(retry.http_status_codes) == {408, 429, 500, 502, 503, 504}
    assert retry.initial_delay < retry.max_delay


def test_parallel_same_name_calls_round_trip_with_the_models_ids():
    """Three manage_anchors removes in one pass. The model's FunctionCall.id
    must come back on the replayed function_call part AND on the matching
    function_response, or the API cannot pair responses to calls and the
    model re-issues the batch every pass (the 2026-11-10 bearings loop)."""
    fcs = [types.SimpleNamespace(name="manage_anchors", args={"action": "remove", "anchor_id": i},
                                 id=f"call-{i}") for i in (1, 2, 3)]
    resp = _fake_resp([_fake_part(function_call=fcs[0], thought_signature=b"s")]
                      + [_fake_part(function_call=fc) for fc in fcs[1:]])
    text, _, calls = extract_response_parts(resp)
    assert [c[3] for c in calls] == ["call-1", "call-2", "call-3"]
    raw, tool_calls = build_raw_content(text, calls)
    results = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tc.id, "content": f"Anchor A-{i} removed."}
        for i, tc in zip((1, 2, 3), tool_calls)]}
    contents = gemini_contents_from_messages([{"role": "assistant", "content": raw}, results])
    call_parts = contents[0]["parts"]
    assert [p["function_call"]["id"] for p in call_parts] == ["call-1", "call-2", "call-3"]
    assert [p["function_call"]["args"]["anchor_id"] for p in call_parts] == [1, 2, 3]
    resp_parts = contents[1]["parts"]
    assert [p["function_response"]["id"] for p in resp_parts] == ["call-1", "call-2", "call-3"]
    assert all(p["function_response"]["name"] == "manage_anchors" for p in resp_parts)
    assert resp_parts[2]["function_response"]["response"]["result"] == "Anchor A-3 removed."


def test_calls_without_a_model_id_replay_without_one():
    """Older models / foreign history: no id was sent, none is invented; the
    response correlates by name as before."""
    raw, tool_calls = build_raw_content("", [("search", {"q": "x"}, None, None)])
    contents = gemini_contents_from_messages([
        {"role": "assistant", "content": raw},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_calls[0].id, "content": "ok"}]},
    ])
    assert "id" not in contents[0]["parts"][0]["function_call"]
    assert "id" not in contents[1]["parts"][0]["function_response"]
