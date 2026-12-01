"""
Pattern Project - Google Gemini client

A secondary LLM client that lets Gemini models be selected from the UI dropdown
alongside Claude. It mirrors the subset of the Anthropic client surface that
llm/router.py consumes: a `chat()` returning a response object with the fields
the router reads, and a `chat_stream()` yielding ``(text_chunk, StreamingState)``
tuples.

DESIGN: provider-shaped history stays Anthropic-shaped everywhere outside this
file. The conversation history, the multi-pass tool loop (agency/tools/
response_helper.py), and `ensure_tool_results` all speak the Anthropic block
format (text / tool_use / tool_result). This client is the ONLY place that
knows about Gemini's wire format: it translates Anthropic-shaped messages and
tool schemas INTO Gemini's `contents`/`FunctionDeclaration` on the way in, and
translates Gemini's `function_call` parts BACK INTO Anthropic-shaped
`raw_content`/`ToolCall` on the way out. That keeps the rest of the system
provider-agnostic and contains all translation risk here.

We deliberately REUSE `ToolCall` and `StreamingState` — now defined in the
provider-neutral `llm/types.py` — so the objects the router/UI receive are
byte-identical regardless of provider (inventing parallel types would invite
drift). anthropic_client re-exports the same classes, so both clients share
one set of dataclasses with no import dependency between them.

LIVE-VERIFICATION STATUS (what scripts/check_gemini.py exercises against a
real key on the shipping models):
  - VERIFIED LIVE: request/response shapes, streaming, usage metadata,
    function-call parsing, tool round-trip incl. thought_signature replay,
    exception `.code`/message for error classification, the model IDs.
  - FUNCTION-RESPONSE ROLE: function responses go on a "user" turn, never
    role "tool". Role "tool" was never supported, only tolerated by some
    backends, and newer models 400 on it mid-tool loop. Four sources agree on
    "user": google-genai documents types.Content.role as "must be either
    'user' or 'model'"; the SDK's own tool loop builds Content(role="user",
    parts=func_response_parts) (chats.py); google-gemini/cookbook's
    Function_calling.ipynb labels the function-result turn "User (SDK)"; and
    neither google-gemini/cookbook nor google-gemini/api-examples contains a
    single role other than "user" and "model".
    Keep the ordering of that evidence in mind: the offline sources are what
    make the choice CORRECT, and a live run only confirms it. A green live
    run is evidence a request was ACCEPTED, never evidence it was right.
    Where the SDK or the reference docs state a contract, that wins over an
    observation, and the observation is the last step, not the first.
  - EXPLICIT PREFIX CACHE (check_gemini.py --probe-cache): a cachedContents
    object holding the system instruction + function declarations
    (+ google_search + its tool_config) is accepted, served from cache,
    reaches the model for a forced tool call, and works with thinking on.
    Minimum 1024 tokens. A request that references a cache AND carries its
    own system_instruction/tools 400s — so the whole prefix lives in the
    cache and the request omits it (see _prefix_parts / _resolve_cache,
    llm/gemini_cache.py). Conversation turns only.
  - EFFORT DIAL: thinking_level Low/Medium/High probe-verified on the
    shipping models (Minimal rejected, so unmapped everywhere);
    include_thoughts verified -> thought summaries feed thinking_text.
  - TOOL-RESULT IMAGES: labeled inline_data parts after the
    function_response, live-verified (model identified a known image). The
    same check live-verified the DUMMY thought-signature fallback (its
    fabricated tool_use ID has no stored signature).
  - NATIVE SEARCH GROUNDING: google_search mixed with the function toolset
    (requires the tool_config include_server_side_tool_invocations opt-in),
    grounding metadata mapped to citations/budget/process panel;
    live-verified.
  - STILL OPEN (low risk): parallel same-name calls correlate by name
    (ambiguous for duplicates, documented limitation).
"""

import base64
import itertools
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Generator, Tuple

from core.logger import log_info, log_warning, log_error
from llm.tool_search_emulation import (
    TOOL_SEARCH_TOOL, TOOL_SEARCH_TOOL_NAME, has_loaded_tools,
)

# Reuse the exact shared dataclasses the router and UI already understand.
from llm.types import (ToolCall, StreamingState, StreamPhase, WebSearchCitation,
                       cache_ratio_line)


# ---------------------------------------------------------------------------
# Per-model capability table (UI effort dropdown + thinking translation).
#
#   effort_levels    levels ADVERTISED to the UI. Empty -> the front-end effort
#                    <select> disables itself (populateEffortOptions handles
#                    the empty case).
#   thinking_levels  UI effort level -> Gemini `thinking_level` sent via
#                    ThinkingConfig. Empty -> thinking_config is omitted
#                    entirely and Gemini uses its own dynamic default.
#   verified         The date `check_gemini.py --probe-thinking` last confirmed
#                    THIS model's ladder against OUR OWN key, or None for
#                    "never probed". This field is why the table can be
#                    trusted: it is machine-read by the smoke test, which
#                    refuses to report "live-verified" while any model under
#                    test carries None. Stamp it ONLY from a green probe of
#                    that exact model ID — never by inference from docs, from
#                    a sibling model, or from the ID it replaced. Bumping a
#                    model ID resets its provenance: move the entry and set
#                    verified back to None, because none of the evidence
#                    transferred with the string.
#
# BOTH mappings are LIVE-PROBED against a real key
# (`check_gemini.py --probe-thinking`). Identical result on both models:
#   Low / Medium / High   accepted (capitalized, per the official cookbook)
#   Minimal               400 "Thinking level MINIMAL is not supported for
#                         this model" — so it stays deliberately unmapped
#   High+include_thoughts accepted, thought summaries returned
# This is the first probe 3.8 Flash has ever had; the ladder had been carried
# on documentation alone across two bumps (3.5 -> 3.7 -> 3.8).
#
# The probe also closed a documentation conflict, and the losing source is the
# one that looks most authoritative. google-gemini/cookbook
# (Get_started_thinking.ipynb, with gemini-3.8-flash as its own default model)
# says a Gemini 3 model takes "minimal", "low", "medium" or "high"; the API
# rejects Minimal on both of ours. That sentence is generic prose covering
# five model IDs, so it is not a per-model contract even though it reads like
# one. Google's own repo is not a substitute for asking Google's API.
#
# Legacy thinking_budget was probed too, and is NOT interchangeable across
# models: budget=0 is accepted by 3.8 Flash but rejected by 3.1 Pro ("this
# model only works in thinking mode"). We send thinking_level exclusively, so
# this costs us nothing — noted only so nobody "simplifies" the effort dial
# onto budgets and reintroduces a per-model 400.
#
# NOTE: `effort_default` below is "high" — the level THIS APP sends when the
# user picks none, carried over from 3.5 Flash and matching the Pro entry.
# A deliberate app choice, not a claim about the model's own default (the
# probe cannot see that, and the sources disagree). It is moot in practice:
# every advertised level maps explicitly, so a request always carries a level
# and the model default never applies.
# UI xhigh/max are not advertised (xhigh on the Gemini 4 Hydrogen and Neon
# rows only); if a persisted setting carries one the row does not map (e.g.
# after switching from a Claude model, or failing over from Hydrogen or Neon)
# it clamps to the default. Keep the two tables in sync: every advertised
# effort level must have a thinking mapping (unit-enforced), and never map a
# level the probe hasn't accepted — that's the silent-400 bug class live
# verification exists to prevent.
# ---------------------------------------------------------------------------
_GEMINI_CAPS: Dict[str, Dict[str, Any]] = {
    "gemini-4-argon": {
        "effort_levels": ("low", "medium", "high"),
        # The API's own default on Argon is "medium" (Gemini 3: "high"), per
        # the cookbook's Get_started_thinking.ipynb. Matching it means an
        # unset UI effort runs the model as Google ships it.
        "effort_default": "medium",
        "thinking_levels": {"low": "Low", "medium": "Medium", "high": "High"},
        # Probed against our key on this exact ID the day it was added:
        # accepted Low/Medium/High (+ include_thoughts returned thought
        # summaries), rejected Minimal ("not supported for this model") —
        # matching the cookbook's documented ladder. The probe also found
        # thinking_budget=0 and =1024 ACCEPTED, where the cookbook says
        # thinking_budget is unsupported on Argon; we send thinking_level
        # exclusively, so nothing here depends on that, noted for the record.
        "verified": "2026-10-14",
    },
    "gemini-4-hydrogen": {
        # Ladder and default as the cookbook documents them for this exact ID
        # (Get_started.ipynb model table, Get_started_thinking.ipynb): low /
        # medium / high (the API's own default) / xhigh, with "minimal" a
        # 400. The cookbook calls xhigh exclusive to Hydrogen; that predates
        # Neon, the only other row that advertises xhigh to the UI.
        "effort_levels": ("low", "medium", "high", "xhigh"),
        "effort_default": "high",
        # "XHIGH" is spelled as the wire enum on purpose. The SDK upper-cases
        # a level it knows ("High" -> HIGH) but passes one it does not know
        # through VERBATIM, and ThinkingLevel only gained XHIGH after 2.30.0
        # (absent in 2.9.0 / 2.29.0 / 2.30.0, present in 3.3.0). Spelled
        # this way the request body is identical whichever SDK version is
        # installed.
        "thinking_levels": {"low": "Low", "medium": "Medium", "high": "High",
                            "xhigh": "XHIGH"},
        # NEVER PROBED: taken from Google's cookbook alone. Stamp only from
        # a green `check_gemini.py --model gemini-4-hydrogen
        # --probe-thinking` (which sends XHIGH too).
        "verified": None,
    },
    "gemini-4-neon": {
        # Same ladder and default as Hydrogen: low / medium / high (the API's
        # own default) / xhigh, as Google's developer guide documents it and
        # the probe below confirmed.
        "effort_levels": ("low", "medium", "high", "xhigh"),
        "effort_default": "high",
        # "XHIGH" as the wire enum, for the reason on Hydrogen's row.
        "thinking_levels": {"low": "Low", "medium": "Medium", "high": "High",
                            "xhigh": "XHIGH"},
        # Probed on this exact ID with `check_gemini.py --probe-thinking`:
        # accepted Low/Medium/High/XHIGH (+ include_thoughts returned thought
        # summaries), rejected Minimal ("not supported for this model"). The
        # installed SDK warned "XHIGH is not a valid ThinkingLevel" and sent
        # it anyway, which is the verbatim pass-through the spelling relies
        # on. The probe also found thinking_budget=0 and =1024 ACCEPTED, where
        # the guide says thinking_budget is a 400 (the same gap as Argon); we
        # send thinking_level exclusively, so nothing here depends on that.
        "verified": "2026-11-19",
    },
    "gemini-3.8-flash": {
        "effort_levels": ("low", "medium", "high"),
        "effort_default": "high",
        "thinking_levels": {"low": "Low", "medium": "Medium", "high": "High"},
        # Probed against our key on this exact ID: accepted Low/Medium/High,
        # rejected Minimal. First probe this model has had.
        "verified": "2026-09-03",
    },
    "gemini-3.1-pro-preview": {
        "effort_levels": ("low", "medium", "high"),
        "effort_default": "high",
        "thinking_levels": {"low": "Low", "medium": "Medium", "high": "High"},
        # Probed against a real key: accepted Low/Medium/High, rejected Minimal.
        "verified": "2026-09-03",
    },
}
# Unknown Gemini models: no effort control until probed (dropdown disables).
# Reaching this table is never deliberate for a SELECTABLE model — it means
# somebody added a model ID and forgot the caps entry, which silently disables
# the effort dial and drops thinking_config from every request. The smoke test
# and an offline test both treat that as a failure; a model that genuinely has
# no effort control gets its own entry with empty effort_levels, so the
# decision is visible instead of implied.
_GEMINI_DEFAULT_CAPS = {"effort_levels": (), "effort_default": "high",
                        "thinking_levels": {}, "verified": None}


def thinking_level_for_effort(caps: Dict[str, Any], effort: Optional[str]) -> Optional[str]:
    """Map a UI effort level to the Gemini `thinking_level` to send, or None
    to omit thinking_config entirely (model default behavior).

    Unset or unrecognized effort falls back to the model's `effort_default`;
    if the default itself has no mapping the answer is None — fail cheap and
    omit, mirroring the Anthropic client's clamp philosophy. Pure/testable."""
    level = _effective_effort(caps, effort)
    return (caps.get("thinking_levels") or {}).get(level) if level else None


def _effective_effort(caps: Dict[str, Any], effort: Optional[str]) -> Optional[str]:
    """The UI-vocabulary effort level a request with these caps runs at, or
    None when no thinking_config is sent. `thinking_level_for_effort` is this
    plus the translation to Gemini's wire spelling."""
    mapping = caps.get("thinking_levels") or {}
    if not mapping:
        return None
    requested = effort if effort in mapping else caps.get("effort_default", "high")
    return requested if requested in mapping else None


def effort_level_for_request(model: str, effort: Optional[str]) -> Optional[str]:
    """The effort level a request to `model` carries, in the UI vocabulary
    (low|medium|high|xhigh), or None when no thinking_config is sent.

    Mirrors the Anthropic client's function of the same name, for the same
    reason: the request path and whatever REPORTS the level (the model line in
    The AI's prompt) read one function. Note the Gemini rule differs from
    Claude's: a level the model does not offer falls to the model's DEFAULT,
    not down to the nearest lower level."""
    return _effective_effort(_get_model_caps(model), effort)

# #2 (interim): Anthropic server-side web_search/web_fetch are stripped for
# Gemini (see gemini_tool_declarations), and unlike the Anthropic path the
# router does not append its own unavailability notice on the Gemini branch. So
# the AI would otherwise assume it can browse. This notice tells it that it
# can't, and points it at delegate_task, which IS available to Gemini (it's a normal
# function tool, not a server tool) and runs its own browser sub-agent. So
# Gemini isn't web-blind; it just reaches the web through delegation.
# (Full native Gemini grounding is deferred: Gemini historically rejects mixing
# google_search grounding with function declarations, which the AI always sends.)
# error_types (classify_error) that are the network's or Google's doing, not
# the request's: a cached request failing this way propagates to the router's
# failover instead of being retried uncached (mirrors check_gemini.TRANSIENT).
GEMINI_TRANSIENT_ERRORS = frozenset(
    {"overloaded", "rate_limited", "server_error", "timeout", "connection_error"})

GEMINI_WEB_TOOLS_NOTICE = (
    "<web_tools_notice>Native web search and web fetch are not available on this "
    "model. Do not claim to have searched the web or fetched a URL directly. If "
    "you need current information or the contents of a web page, use the "
    "delegate_task tool to browse the web instead.</web_tools_notice>"
)

# When native google_search grounding IS attached (Gemini 3 allows mixing
# built-in tools with function declarations — live-verified via the smoke
# test's grounding check), the no-web notice above would be false. Direct URL
# fetching stays unavailable: Gemini's url_context tool cannot honor the
# per-domain allowlist that governs Anthropic web_fetch, so page reads still
# route through delegate_task.
GEMINI_NATIVE_SEARCH_NOTICE = (
    "<web_tools_notice>Native Google Search grounding is enabled for this "
    "request — you can search the web directly and cite sources. Direct URL "
    "fetching is still unavailable: to read a specific web page, use the "
    "delegate_task tool.</web_tools_notice>"
)

# The Anthropic path defers most tools behind native tool search, and the
# system prompt's <discoverable_tools> block tells the AI so. Gemini has no
# native tool search. With the emulation on (GEMINI_TOOL_SEARCH_EMULATION_
# ENABLED, the default), gemini_tool_declarations ships the resident core
# plus a client-implemented `tool_search` function and the block is TRUE, so
# nothing is appended. With it off, every tool ships live and this notice
# corrects the block. Appended only when the request's tool list actually
# carried deferral marks, so a run with TOOL_SEARCH_ENABLED=false (no block
# to contradict) stays quiet either way.
GEMINI_ALL_TOOLS_LOADED_NOTICE = (
    "<tool_loading_notice>On this model every tool is loaded directly: there "
    "is no tool-search tool and nothing is deferred. Disregard instructions to "
    "search for hidden or on-demand tools — a tool you don't see declared is "
    "not available on this turn.</tool_loading_notice>"
)

# #8: Gemini candidate finish reasons / prompt block reasons that mean the
# content was withheld by safety/policy (as opposed to a normal STOP). Used to
# turn a silent empty reply into a clear, classified failure.
_SAFETY_FINISH_REASONS = frozenset({
    "SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY",
})


def _get_model_caps(model: str) -> Dict[str, Any]:
    """Capability flags for a Gemini model, falling back to defaults."""
    if model in _GEMINI_CAPS:
        return _GEMINI_CAPS[model]
    for prefix, caps in _GEMINI_CAPS.items():
        if model.startswith(prefix):
            return caps
    return _GEMINI_DEFAULT_CAPS


def caps_provenance(model: str) -> Tuple[bool, Optional[str]]:
    """How much we actually KNOW about `model`'s effort ladder.

    Returns ``(has_own_entry, verified_date_or_None)``:
      - (False, None)   no entry at all — falls through to _GEMINI_DEFAULT_CAPS,
                        so the effort dial silently disables and thinking_config
                        is dropped. For a selectable model this is a mistake,
                        not a choice.
      - (True, None)    an entry exists but its ladder has never been probed
                        against a real key. This is the silent-400 bug
                        class: an unaccepted
                        thinking_level 400s as invalid_request, which is NOT
                        failover-eligible, so it kills the turn.
      - (True, "date")  probed green against our key on that date.

    Pure (no SDK, no network) so both the offline suite and the live smoke test
    read the same source of truth."""
    caps = _get_model_caps(model)
    if caps is _GEMINI_DEFAULT_CAPS:
        return False, None
    return True, caps.get("verified")


def describe_caps_provenance(model: str) -> str:
    """One-line human-readable form of caps_provenance(), for the smoke test."""
    has_entry, verified = caps_provenance(model)
    if not has_entry:
        return "NO CAPS ENTRY — effort dial disabled, thinking_config dropped"
    if not verified:
        return "entry present, ladder NEVER PROBED against this key"
    return f"probed green {verified}"


def get_model_effort_capabilities(model: str) -> Dict[str, Any]:
    """Public helper for the UI, mirroring the Anthropic client's function of the
    same name: the effort levels a Gemini model accepts and its default. Drives
    the front-end effort dropdown so it never offers a level Gemini would reject.
    """
    caps = _get_model_caps(model)
    return {
        "effort_levels": list(caps.get("effort_levels", ())),
        "effort_default": caps.get("effort_default", "high"),
    }


@dataclass
class GeminiResponse:
    """Non-streaming response, exposing exactly the fields llm/router.py reads
    off a client response (see LLMRouter._send_to_provider). Self-contained so
    this module owns its response shape; the router maps it into LLMResponse."""
    text: str
    input_tokens: int
    output_tokens: int
    success: bool
    error: Optional[str] = None
    error_type: Optional[str] = None
    stop_reason: Optional[str] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    raw_content: List[Any] = field(default_factory=list)
    thinking_text: str = ""
    # Cache measurement: input tokens Google
    # billed at the cached rate, from usage_metadata. input_tokens above is
    # the UNCACHED remainder (see split_usage), matching LLMResponse's
    # convention: full prompt size = input_tokens + cache_read_input_tokens.
    cache_read_input_tokens: int = 0
    # Tokens written to a NEW explicit cache entry on this request (billed at
    # the standard input rate); 0 on a hit or an uncached request.
    cache_creation_input_tokens: int = 0
    # Anthropic server-tool fields the router copies through; always inert here.
    web_searches_used: int = 0
    web_fetches_used: int = 0
    citations: List[Any] = field(default_factory=list)
    server_tool_details: List[Dict[str, Any]] = field(default_factory=list)

    def has_tool_calls(self) -> bool:
        return len(self.tool_calls) > 0


# ===========================================================================
# Pure translation helpers (no SDK, no network -> unit-tested offline).
# These are the highest-risk logic; isolating them from I/O is intentional.
# ===========================================================================

def gemini_tool_declarations(anthropic_tools: Optional[List[Dict[str, Any]]],
                             emulate_search: Optional[bool] = None) -> List[Dict[str, Any]]:
    """Translate Anthropic tool defs -> Gemini FunctionDeclaration kwargs.

    With the tool-search emulation on (the default), deferred tools are NOT
    declared: the resident core ships plus one client-implemented
    ``tool_search`` function, and a tool the model loads through it is
    declared on the following passes (the loop un-defers it; see
    llm/tool_search_emulation.py). With the emulation off, every
    client tool ships live as before.

    ``emulate_search``: None (default) follows the config flag; a caller that
    cannot add declarations after the fact — the Live API session, which
    declares its tools once at connect — passes False to keep the full set.

    Anthropic: {"name", "description", "input_schema": <JSON Schema>}
    Gemini:    {"name", "description", "parameters_json_schema": <JSON Schema>}

    google-genai's FunctionDeclaration accepts raw JSON Schema via
    `parameters_json_schema`, so this is essentially a key rename — no
    OpenAPI-type rewrite. Server-side Anthropic tools have no client schema
    and are dropped: web_search/web_fetch by name (Gemini grounding is out of
    v1 scope), and any entry carrying a versioned ``type`` (the tool-search
    tool) — Gemini would otherwise receive a parameterless function nothing
    executes. ``defer_loading`` and ``loaded_by_search`` are dropped: Gemini
    knows only declared functions. Emulation off: every client tool ships
    live and the system instruction says so (GEMINI_ALL_TOOLS_LOADED_NOTICE).
    """
    emulate = (tool_search_emulated(anthropic_tools) if emulate_search is None
               else bool(emulate_search) and has_deferred_tools(anthropic_tools))
    decls: List[Dict[str, Any]] = []
    for tool in anthropic_tools or []:
        name = tool.get("name")
        if not name or name in ("web_search", "web_fetch") or "type" in tool:
            continue
        if emulate and tool.get("defer_loading"):
            # Found by the emulated search, declared once loaded.
            continue
        decl: Dict[str, Any] = {
            "name": name,
            "description": tool.get("description", ""),
        }
        schema = tool.get("input_schema")
        if schema:
            decl["parameters_json_schema"] = schema
        decls.append(decl)
    if emulate and not any(d["name"] == TOOL_SEARCH_TOOL_NAME for d in decls):
        decls.append({
            "name": TOOL_SEARCH_TOOL["name"],
            "description": TOOL_SEARCH_TOOL["description"],
            "parameters_json_schema": TOOL_SEARCH_TOOL["input_schema"],
        })
    return decls


def tool_search_emulated(anthropic_tools: Optional[List[Dict[str, Any]]]) -> bool:
    """True when this request runs the emulated tool search: the flag is on
    and the list was shaped for tool search (carries deferral marks). With
    no deferral there is nothing to emulate and every tool ships live."""
    import config
    return (bool(getattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", True))
            and has_deferred_tools(anthropic_tools))


def has_deferred_tools(anthropic_tools: Optional[List[Dict[str, Any]]]) -> bool:
    """True when the tool list was shaped for native tool search (some entry
    carries ``defer_loading``). That is the one condition under which the
    system prompt claims tools are hidden, so it is the one condition under
    which Gemini's system instruction must say they are not."""
    return any(tool.get("defer_loading") for tool in anthropic_tools or [])


def _tool_result_images(content: Any) -> List[Dict[str, Any]]:
    """Collect image blocks from an Anthropic tool_result `content` list as
    Gemini inline_data parts. Companion to _tool_result_content_to_text():
    that helper flattens the text; this one carries the images, which
    would otherwise be dropped."""
    if not isinstance(content, list):
        return []
    images: List[Dict[str, Any]] = []
    for block in content:
        if _block_get(block, "type") == "image":
            img = _image_part_from_anthropic(_block_get(block, "source", {}) or {})
            if img:
                images.append(img)
    return images


def _tool_result_content_to_text(content: Any) -> str:
    """Flatten an Anthropic tool_result `content` (str | list of blocks) to text.
    Image blocks are handled separately by _tool_result_images() — Gemini
    function_response payloads must be JSON, so media cannot ride inside them."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text" or "text" in b:
                    parts.append(b.get("text", ""))
                else:
                    parts.append("")  # non-text block (e.g. image) -> dropped
            else:
                parts.append(str(b))
        return "\n".join(p for p in parts if p)
    return str(content)


def _block_get(block: Any, key: str, default=None):
    """Read a field from a content block that may be a dict or an SDK object."""
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _image_part_from_anthropic(source: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Anthropic base64 image block -> Gemini inline_data part, or None."""
    if isinstance(source, dict) and source.get("type") == "base64":
        return {"inline_data": {
            "mime_type": source.get("media_type", "application/octet-stream"),
            "data": source.get("data", ""),
        }}
    return None


def gemini_contents_from_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Translate Anthropic-format messages -> Gemini `contents` (wire dicts).

    Handles every message shape this codebase produces:
      - plain string content (user/assistant)
      - multimodal user content arrays (text + base64 image blocks)
      - assistant raw_content with text + tool_use blocks (continuation turns)
      - user content arrays with tool_result blocks

    Gemini correlates function responses by the model's call ``id`` when it
    sent one, else by tool NAME. Anthropic tool_result blocks carry only our
    synthesized `tool_use_id`, so we build an id->name map from the tool_use
    blocks seen earlier in the SAME message list to label function responses,
    and re-attach the model's own id (remembered by build_raw_content) to both
    the replayed function_call part and its function_response. Without the id,
    parallel same-name calls cannot be paired with their responses and the
    model re-issues the batch every pass.
    """
    id_to_name: Dict[str, str] = {}
    contents: List[Dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        g_role = "model" if role == "assistant" else "user"
        parts: List[Dict[str, Any]] = []
        response_parts: List[Dict[str, Any]] = []  # function responses (role 'user')
        image_parts: List[Dict[str, Any]] = []     # tool-result images (user role)

        if isinstance(content, str):
            if content:
                parts.append({"text": content})
        elif isinstance(content, list):
            for block in content:
                btype = _block_get(block, "type")
                if btype == "text" or (btype is None and _block_get(block, "text") is not None):
                    text = _block_get(block, "text", "")
                    if text:
                        parts.append({"text": text})
                elif btype == "tool_use":
                    name = _block_get(block, "name", "")
                    bid = _block_get(block, "id")
                    if bid:
                        id_to_name[bid] = name
                    # Gemini 3 validates replayed function_call parts carry the
                    # thought_signature they arrived with (dummy for foreign/
                    # unknown calls — see _signature_for).
                    function_call: Dict[str, Any] = {
                        "name": name,
                        "args": _block_get(block, "input", {}) or {},
                    }
                    gemini_id = _gemini_id_for(bid)
                    if gemini_id:
                        function_call["id"] = gemini_id
                    parts.append({
                        "function_call": function_call,
                        "thought_signature": _signature_for(bid),
                    })
                elif btype == "tool_result":
                    tuid = _block_get(block, "tool_use_id")
                    name = id_to_name.get(tuid, tuid or "tool")
                    result_content = _block_get(block, "content")
                    function_response: Dict[str, Any] = {
                        "name": name,
                        "response": {"result": _tool_result_content_to_text(
                            result_content)},
                    }
                    gemini_id = _gemini_id_for(tuid)
                    if gemini_id:
                        function_response["id"] = gemini_id
                    response_parts.append({"function_response": function_response})
                    # Images can't ride inside the JSON
                    # function_response; attach them as labeled inline_data
                    # parts on an adjacent user turn so the model can both see
                    # them and correlate them with the tool that produced them.
                    for img in _tool_result_images(result_content):
                        image_parts.append(
                            {"text": f"[image attached from {name} tool result]"})
                        image_parts.append(img)
                elif btype == "image":
                    img = _image_part_from_anthropic(_block_get(block, "source", {}))
                    if img:
                        parts.append(img)

        if parts:
            contents.append({"role": g_role, "parts": parts})
        if response_parts:
            # Function responses ride on a USER turn. This is not a style
            # choice: `types.Content.role` is documented as "must be either
            # 'user' or 'model'", and google-genai's own tool loop builds
            # `types.Content(role="user", parts=func_response_parts)`
            # (chats.py). Role "tool" was tolerated by some older backends
            # but newer ones reject it outright:
            #   400 INVALID_ARGUMENT - Role 'tool' is not supported.
            # Tolerated is not supported; follow the SDK.
            contents.append({"role": "user", "parts": response_parts})
        if image_parts:
            # Tool-result images follow their function responses as a further
            # user turn (Gemini accepts consecutive same-role contents).
            contents.append({"role": "user", "parts": image_parts})

    return contents


# --- Thought signatures (Gemini 3 function-calling requirement) -------------
# Gemini 3 strictly validates that every function_call part replayed within the
# CURRENT turn (all model/tool steps since the last plain user message — i.e.
# exactly our multi-pass tool loop) carries the thought_signature it was born
# with, in the same part; omitting it 400s the request. Signatures are captured
# from response parts and stored per synthesized tool ID, in-process only:
# strict validation never spans a restart, and calls with no known signature
# (Claude-originated history after a mid-conversation provider switch, or a
# previous process) fall back to the dummy value Google documents for exactly
# that purpose. See https://ai.google.dev/gemini-api/docs/thought-signatures
GEMINI_DUMMY_THOUGHT_SIGNATURE = "context_engineering_is_the_way_to_go"

_TOOL_SIGNATURES: "OrderedDict[str, str]" = OrderedDict()
_TOOL_SIGNATURES_MAX = 4096  # bound memory in a long-running process


def _remember_signature(call_id: str, signature: str) -> None:
    _TOOL_SIGNATURES[call_id] = signature
    while len(_TOOL_SIGNATURES) > _TOOL_SIGNATURES_MAX:
        _TOOL_SIGNATURES.popitem(last=False)


def _signature_for(call_id: Optional[str]) -> str:
    return _TOOL_SIGNATURES.get(call_id, GEMINI_DUMMY_THOUGHT_SIGNATURE)


# The model's own FunctionCall.id per synthesized tool ID, remembered the
# same way signatures are (in-process, bounded) and replayed on both the
# function_call part and its function_response. None when the model sent no
# id (older models, foreign history): the response then correlates by name,
# which is all it ever could before.
_TOOL_CALL_IDS: "OrderedDict[str, str]" = OrderedDict()


def _remember_call_id(call_id: str, gemini_id: str) -> None:
    _TOOL_CALL_IDS[call_id] = gemini_id
    while len(_TOOL_CALL_IDS) > _TOOL_SIGNATURES_MAX:
        _TOOL_CALL_IDS.popitem(last=False)


def _gemini_id_for(call_id: Optional[str]) -> Optional[str]:
    return _TOOL_CALL_IDS.get(call_id) if call_id else None


def _normalize_signature(sig: Any) -> Optional[str]:
    """SDK parts carry thought_signature as bytes; the JSON wire format is a
    base64 string. Normalize to str, None if absent/empty."""
    if not sig:
        return None
    if isinstance(sig, (bytes, bytearray)):
        return base64.b64encode(bytes(sig)).decode("ascii")
    return str(sig)


def extract_response_parts(resp: Any) -> Tuple[str, str, List[Tuple[str, Dict[str, Any], Optional[str], Optional[str]]]]:
    """Walk a response/chunk's candidates[0].content.parts and return
    ``(text, thinking, [(name, args, thought_signature_or_None, call_id_or_None), ...])``.

    The call id is the model's own ``FunctionCall.id`` ("if populated, the
    client [is] to execute the function_call and return the response with
    the matching id"). It is what lets the API pair the responses of
    PARALLEL SAME-NAME calls — three manage_anchors removes in one pass —
    with their calls; by name alone that batch is unresolvable, and the
    model re-issues it every pass.

    This replaces the SDK's convenience accessors on the response path:
    ``resp.text`` warns (and concatenates oddly) when function_call parts are
    present, and ``resp.function_calls`` drops each part's thought_signature —
    which Gemini 3 requires back on replay. Parts flagged ``thought`` (thought
    summaries, present when include_thoughts is on) are kept OUT of the
    user-facing text and returned separately as ``thinking`` for the UI
    reasoning panel. Duck-typed so it works on full responses, stream chunks,
    and simple test fakes; falls back to the accessors when the candidate
    shape is missing.
    """
    candidates = getattr(resp, "candidates", None) or []
    content = getattr(candidates[0], "content", None) if candidates else None
    parts = getattr(content, "parts", None) if content is not None else None
    if parts is None:
        # Defensive fallback to the accessors (no signatures/thoughts there).
        text = getattr(resp, "text", None) or ""
        calls = [(getattr(fc, "name", ""), dict(getattr(fc, "args", {}) or {}), None,
                  getattr(fc, "id", None) or None)
                 for fc in (getattr(resp, "function_calls", None) or [])]
        return text, "", calls

    text_pieces: List[str] = []
    thinking_pieces: List[str] = []
    calls: List[Tuple[str, Dict[str, Any], Optional[str], Optional[str]]] = []
    for part in parts:
        fc = getattr(part, "function_call", None)
        if fc is not None:
            calls.append((getattr(fc, "name", "") or "",
                          dict(getattr(fc, "args", {}) or {}),
                          _normalize_signature(getattr(part, "thought_signature", None)),
                          getattr(fc, "id", None) or None))
            continue
        part_text = getattr(part, "text", None)
        if not part_text:
            continue
        if getattr(part, "thought", False):
            thinking_pieces.append(part_text)
        else:
            text_pieces.append(part_text)
    return "".join(text_pieces), "".join(thinking_pieces), calls


# Synthesized tool-call IDs (Gemini function calls carry no ID). The multi-pass
# tool loop and ensure_tool_results correlate tool_result -> tool_use by ID, so
# IDs must be distinct wherever they can coexist in one message list: a random
# per-process prefix plus a monotonic counter makes them unique across
# continuation passes AND across restarts (stored context can contain IDs from
# a previous run). Consumers treat IDs as opaque; only the `srvtoolu_` prefix is
# special-cased elsewhere (server tools), which `gtool_` can never collide with.
_TOOL_ID_PREFIX = uuid.uuid4().hex[:6]
_tool_id_counter = itertools.count()


def build_raw_content(text: str, calls: List[Tuple]
                      ) -> Tuple[List[Dict[str, Any]], List[ToolCall]]:
    """Build Anthropic-shaped raw_content blocks + ToolCall list from a Gemini
    response's text and function calls. IDs are synthesized (see
    _TOOL_ID_PREFIX above); gemini_contents_from_messages maps the same ID back
    to the call name when history is replayed.

    `calls` is a list of (name, args_dict), (name, args_dict,
    thought_signature) or (name, args_dict, thought_signature, gemini_call_id)
    tuples so this stays SDK-free/testable. Signatures and the model's call
    ids are remembered per synthesized ID (NOT stored in the block — the
    Anthropic API would reject the foreign keys if the user switches back to
    Claude and this history is replayed there) and re-attached by
    gemini_contents_from_messages.
    """
    raw_content: List[Dict[str, Any]] = []
    tool_calls: List[ToolCall] = []
    if text:
        raw_content.append({"type": "text", "text": text})
    for call in calls:
        name, args = call[0], call[1] or {}
        signature = call[2] if len(call) > 2 else None
        gemini_id = call[3] if len(call) > 3 else None
        call_id = f"gtool_{_TOOL_ID_PREFIX}_{next(_tool_id_counter)}"
        if signature:
            _remember_signature(call_id, signature)
        if gemini_id:
            _remember_call_id(call_id, gemini_id)
        raw_content.append({
            "type": "tool_use", "id": call_id, "name": name, "input": args,
        })
        tool_calls.append(ToolCall(id=call_id, name=name, input=args))
    return raw_content, tool_calls


def split_usage(usage: Any) -> Tuple[int, int, int]:
    """Read ``usage_metadata`` into ``(uncached_input, output, cached_input)``.

    Gemini's ``prompt_token_count`` INCLUDES the tokens served from cache
    (cookbook Caching.ipynb: cached tokens appear in prompt_token_count but
    are billed at the cached rate). The router and cost ledger use the
    Anthropic convention instead — ``tokens_in`` is the uncached remainder
    and the full prompt is ``tokens_in + cache_read`` — so the cached count
    is subtracted here, once, and every consumer downstream (ledger USD
    estimate, [Cache] ratio line, prompt export) reads the same numbers for
    both providers. Duck-typed/pure; a missing or partial usage reads as 0s."""
    if usage is None:
        return 0, 0, 0
    prompt = getattr(usage, "prompt_token_count", 0) or 0
    out = getattr(usage, "candidates_token_count", 0) or 0
    cached = getattr(usage, "cached_content_token_count", 0) or 0
    return max(0, prompt - cached), out, cached


def log_cache_ratio(uncached: int, cached: int, created: int = 0,
                    explicit: bool = False) -> None:
    """The per-request [Cache] line for Gemini. Unlike the Anthropic client,
    this logs even when nothing was cached: the whole point of the
    measurement is to SEE a zero hit rate, and a line that only fires on
    hits made a run of misses look like silence. `explicit` labels a request
    that referenced a cachedContents entry (conversation turns); `created` is
    the size of an entry this request created (no write premium on Gemini —
    creation bills at the standard input rate plus hourly storage)."""
    if not (uncached or cached or created):
        return
    label = "explicit" if explicit else "implicit"
    log_info(f"Gemini {label}: {cache_ratio_line(uncached, cached, created)}",
             prefix="[Cache]")


def strip_cache_markers(system_prompt: Optional[str]) -> Optional[str]:
    """Remove the Anthropic prompt-cache breakpoint marker from a system prompt.

    The prompt builder embeds `config.PROMPT_CACHE_BREAKPOINT` (an HTML comment,
    e.g. `<!-- cache-breakpoint -->`) as the split point the Anthropic client
    uses to set cache_control. Gemini has no such mechanism, so the marker would
    otherwise pass through verbatim into `system_instruction` as stray text.
    Harmless (a model ignores HTML comments) but untidy — strip it, and collapse
    the blank lines it leaves behind. Pure/testable; config imported lazily."""
    if not system_prompt:
        return system_prompt
    try:
        import config
        marker = getattr(config, "PROMPT_CACHE_BREAKPOINT", "")
    except Exception:
        marker = "<!-- cache-breakpoint -->"
    if marker and marker in system_prompt:
        system_prompt = system_prompt.replace(marker, "")
        # Collapse runs of 3+ newlines the removal may create back to a blank line.
        while "\n\n\n" in system_prompt:
            system_prompt = system_prompt.replace("\n\n\n", "\n\n")
        system_prompt = system_prompt.strip("\n")
    return system_prompt


def _finish_reason_name(finish_reason: Any) -> str:
    """Normalize a finish_reason (enum with .name, or a bare string/int) to an
    upper-case name for comparison."""
    if finish_reason is None:
        return ""
    name = getattr(finish_reason, "name", None)
    return str(name if name is not None else finish_reason).upper()


def safety_block_reason(resp: Any) -> Optional[str]:
    """Return a human-readable reason if a Gemini response was withheld by
    safety/policy, else None. Covers both shapes:
      - prompt blocked: `resp.prompt_feedback.block_reason` is set, OR
      - output blocked: a candidate's `finish_reason` is a safety reason.

    Duck-typed (getattr only) so it works on full responses AND on streamed
    chunks, and is unit-testable with simple fakes. This is what stops a safety
    block from surfacing as a silent empty success (#8)."""
    pf = getattr(resp, "prompt_feedback", None)
    if pf is not None:
        br = getattr(pf, "block_reason", None)
        if br:
            return f"prompt blocked ({_finish_reason_name(br) or br})"
    for cand in (getattr(resp, "candidates", None) or []):
        name = _finish_reason_name(getattr(cand, "finish_reason", None))
        if name in _SAFETY_FINISH_REASONS:
            return f"output blocked ({name})"
    return None


def _terminal_finish_reason(resp: Any) -> str:
    """Normalized finish_reason name of the first candidate ('' if absent)."""
    candidates = getattr(resp, "candidates", None) or []
    if not candidates:
        return ""
    return _finish_reason_name(getattr(candidates[0], "finish_reason", None))


def empty_response_error_type(resp: Any) -> Optional[str]:
    """Classify an HTTP-200 response that yielded no text and no calls.

    MALFORMED_FUNCTION_CALL (live-seen 2026-07-02 on Pro, intermittent): the
    model emitted a function call Google's own parser rejected — the candidate
    comes back empty. Returned as "server_error" so the normal retry/failover
    machinery handles it (Pro→Flash) instead of surfacing a silent empty
    success. Other empty shapes return None: log-only until the diagnostics
    show a pattern worth classifying."""
    if _terminal_finish_reason(resp) == "MALFORMED_FUNCTION_CALL":
        return "server_error"
    return None


def describe_empty_response(resp: Any) -> str:
    """One-line diagnostic for a Gemini response that yielded no text and no
    function calls (live-seen 2026-07-02 terminating a tool loop silently).
    Reports finish_reason and a part inventory so the log shows WHAT came back
    (e.g. thought-only parts) without dumping content. Duck-typed/pure."""
    candidates = getattr(resp, "candidates", None) or []
    if not candidates:
        return "no candidates"
    cand = candidates[0]
    finish = _finish_reason_name(getattr(cand, "finish_reason", None)) or "?"
    content = getattr(cand, "content", None)
    parts = getattr(content, "parts", None) if content is not None else None
    if not parts:
        return f"finish_reason={finish}, no parts"
    inventory = []
    for part in parts:
        if getattr(part, "function_call", None) is not None:
            inventory.append("function_call")
        elif getattr(part, "thought", False):
            inventory.append("thought")
        elif getattr(part, "text", None):
            inventory.append("text")
        else:
            inventory.append("empty")
    return f"finish_reason={finish}, parts=[{', '.join(inventory)}]"


def compose_system_instruction(system_prompt: Optional[str],
                               native_search: bool = False,
                               tools_deferred: bool = False) -> str:
    """Build Gemini's system_instruction: strip the Anthropic cache marker (#6),
    then append the notices matching what this request actually has — the
    no-web notice (#2) when grounding is off/exhausted, or the native-search
    notice when google_search is attached; plus the all-tools-loaded notice
    when the tool list was shaped for tool search (`tools_deferred`), since
    the prompt's discoverable-tools block is false on Gemini. Pure/testable."""
    system_prompt = strip_cache_markers(system_prompt)
    notices = [GEMINI_NATIVE_SEARCH_NOTICE if native_search else GEMINI_WEB_TOOLS_NOTICE]
    if tools_deferred:
        notices.append(GEMINI_ALL_TOOLS_LOADED_NOTICE)
    parts = ([system_prompt] if system_prompt else []) + notices
    return "\n\n".join(parts)


def extract_grounding(resp: Any, full_text: str = ""
                      ) -> Tuple[int, List[WebSearchCitation], List[Dict[str, Any]]]:
    """Read google_search grounding metadata off a response/final chunk.

    Returns ``(searches_used, citations, server_tool_details)`` in the exact
    shapes the router/UI already consume from the Anthropic path:
    searches_used feeds the daily budget recorder, citations are
    WebSearchCitation(cited_text, title, url), and server_tool_details renders
    the process panel's web_search entries. Field names per Google's docs:
    candidates[0].grounding_metadata with web_search_queries,
    grounding_chunks[i].web.uri/.title, and grounding_supports[j].segment +
    grounding_chunk_indices. cited_text prefers segment.text and falls back to
    slicing full_text by segment indices. Duck-typed/pure."""
    candidates = getattr(resp, "candidates", None) or []
    gm = getattr(candidates[0], "grounding_metadata", None) if candidates else None
    if gm is None:
        return 0, [], []

    queries = [str(q) for q in (getattr(gm, "web_search_queries", None) or [])]
    sources: List[Tuple[str, str]] = []
    for ch in (getattr(gm, "grounding_chunks", None) or []):
        web = getattr(ch, "web", None)
        if web is not None:
            sources.append((getattr(web, "title", "") or "",
                            getattr(web, "uri", "") or ""))

    # First supporting text segment per chunk index -> cited_text.
    cited: Dict[int, str] = {}
    for sup in (getattr(gm, "grounding_supports", None) or []):
        seg = getattr(sup, "segment", None)
        seg_text = getattr(seg, "text", None) if seg is not None else None
        if not seg_text and seg is not None and full_text:
            start = getattr(seg, "start_index", None) or 0
            end = getattr(seg, "end_index", None)
            if end:
                seg_text = full_text[start:end]
        if not seg_text:
            continue
        for idx in (getattr(sup, "grounding_chunk_indices", None) or []):
            cited.setdefault(idx, seg_text)

    citations = [WebSearchCitation(cited_text=cited.get(i, ""), title=title, url=url)
                 for i, (title, url) in enumerate(sources)]
    searches_used = len(queries) if queries else (1 if sources else 0)
    details = [{"name": "web_search", "input": {"query": q}} for q in queries]
    if not details and searches_used:
        details = [{"name": "web_search", "input": {}}]
    return searches_used, citations, details


def classify_error(exc: Exception) -> str:
    """Map a Gemini SDK exception to the router's error vocabulary
    ("overloaded" | "rate_limited" | "server_error" | "auth_error" |
    "connection_error" | "not_found" | "invalid_request"). Best-effort by
    status code then message substring. Live-verified 2026-07: google-genai
    exceptions expose `.code` and the message embeds the status name."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    if code in (401, 403):
        return "auth_error"
    # 400/404 are OUR bug or OUR config, not Google's weather. Live-verified:
    # letting them fall through to "server_error" made a real break (missing
    # thought_signature) and a wrong model ID both report as "transient —
    # rerun" in the smoke test. not_found stays failover-eligible in the
    # router (a bad model ID should degrade to the alternate Gemini model);
    # invalid_request does not (the same request would fail there too).
    if code == 400:
        return "invalid_request"
    if code == 404:
        return "not_found"
    if code == 429:
        return "rate_limited"
    if code in (500, 502, 503, 504):
        return "server_error"
    msg = str(exc).lower()
    if "not_found" in msg or "not found" in msg:
        return "not_found"
    if "invalid_argument" in msg:
        return "invalid_request"
    if "api key" in msg or "unauthor" in msg or "permission" in msg:
        return "auth_error"
    if "quota" in msg or "rate limit" in msg or "resource_exhausted" in msg:
        return "rate_limited"
    if "overloaded" in msg or "unavailable" in msg:
        return "overloaded"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "connection" in msg:
        return "connection_error"
    return "server_error"


# ===========================================================================
# SDK-backed client. The methods below wrap the pure helpers above with
# google-genai I/O. They are written against the documented SDK surface and
# must be exercised against a live key before being trusted in production.
# ===========================================================================

# Transient-failure retry ladder handed to google-genai (see _get_client).
# 408/429/5xx is the cookbook's list; the SDK backs off exponentially with
# jitter between attempts. Three attempts (~1s + ~2s of waiting) is the same
# budget as config.API_RETRY_MAX_ATTEMPTS on the Anthropic side.
GEMINI_HTTP_RETRY_ATTEMPTS = 3
GEMINI_HTTP_RETRY_INITIAL_DELAY = 1.0   # seconds
GEMINI_HTTP_RETRY_MAX_DELAY = 8.0       # seconds
GEMINI_HTTP_RETRY_STATUS_CODES = (408, 429, 500, 502, 503, 504)


class GeminiClient:
    """Google Gemini client mirroring the Anthropic client surface the router uses."""

    def __init__(self, api_key: str, model: str = "gemini-3.8-flash",
                 max_tokens: int = 64000, timeout: int = 120):
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.timeout = timeout
        self._client = None
        self._prefix_cache = None  # llm.gemini_cache.GeminiPrefixCache, on first cached turn

    def _get_client(self):
        """Lazy-load the google-genai client (only when a Gemini model is used)."""
        if self._client is None:
            try:
                from google import genai  # noqa: F401
            except ImportError:
                raise ImportError(
                    "google-genai package not installed. Run: pip install google-genai")
            from google import genai
            from google.genai import types
            # SDK-level retry on transient HTTP failures, the shape the
            # cookbook recommends (quickstarts/Error_handling.ipynb:
            # HttpRetryOptions on 408/429/5xx). The router's model failover
            # still catches what survives this; the ladder is shorter than
            # the cookbook's 5x/30s so a genuinely overloaded model fails
            # over within seconds instead of stalling a streamed reply.
            retry = types.HttpRetryOptions(
                attempts=GEMINI_HTTP_RETRY_ATTEMPTS,
                initial_delay=GEMINI_HTTP_RETRY_INITIAL_DELAY,
                max_delay=GEMINI_HTTP_RETRY_MAX_DELAY,
                http_status_codes=list(GEMINI_HTTP_RETRY_STATUS_CODES),
            )
            self._client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(retry_options=retry))
        return self._client

    def is_available(self) -> bool:
        """True if a key is set and the SDK imports. Mirrors AnthropicClient."""
        if not self.api_key:
            return False
        try:
            self._get_client()
            return True
        except Exception:
            return False

    def _prefix_parts(self, system_prompt: Optional[str],
                      tools: Optional[List[Dict[str, Any]]], enable_web_search: bool):
        """The request's stable PREFIX as ``(system_instruction, decls,
        config_tools, tool_config)`` — one builder for its two homes. A plain
        request carries these inline (`_build_config`); a cached conversation
        turn puts the same objects inside the cachedContents entry
        (`_resolve_cache`) and omits them from the request, because the API
        forbids both at once. Building them in one place is what keeps the
        cache KEY honest: it hashes exactly what a plain request would send."""
        from google.genai import types
        system_instruction = compose_system_instruction(
            system_prompt, native_search=enable_web_search,
            # The all-tools-loaded notice corrects the prompt's discoverable-
            # tools block only when that block is false here: deferral marks
            # present and no emulated search to honor them.
            tools_deferred=has_deferred_tools(tools) and not tool_search_emulated(tools))
        config_tools: List[Any] = []
        decls = gemini_tool_declarations(tools)
        if decls:
            config_tools.append(types.Tool(function_declarations=[
                types.FunctionDeclaration(**d) for d in decls]))
        if enable_web_search:
            # Native google_search grounding, alongside the function toolset
            # (Gemini 3 supports mixing built-in and custom tools). The router
            # gates this on the same daily budget as Anthropic web_search;
            # Gemini has no per-request cap parameter, so usage is recorded
            # after the fact from grounding metadata instead.
            config_tools.append(types.Tool(google_search=types.GoogleSearch()))
        tool_config = None
        if enable_web_search and decls:
            # Live-found 2026-07-02: mixing built-in tools with function
            # calling 400s unless explicitly opted in (the error names this
            # exact flag).
            tool_config = types.ToolConfig(include_server_side_tool_invocations=True)
        return system_instruction, decls, config_tools, tool_config

    def _get_prefix_cache(self, ttl_seconds: int):
        """The per-client prefix-cache registry (llm/gemini_cache.py), built
        on first use so the module is never imported on the uncached path."""
        if self._prefix_cache is None:
            from llm.gemini_cache import GeminiPrefixCache
            self._prefix_cache = GeminiPrefixCache(ttl_seconds)
        return self._prefix_cache

    def _resolve_cache(self, use_model: str, system_prompt: Optional[str],
                       tools: Optional[List[Dict[str, Any]]], enable_web_search: bool,
                       cache: bool) -> Tuple[Optional[str], Optional[str], int]:
        """``(cache_name, key, created_tokens)`` for this request, or
        ``(None, None, 0)`` to send it uncached: the router did not ask
        (`cache` is True only for conversation turns), a kill switch is off,
        the prefix is below the minimum, or creation failed. Never raises —
        the worst outcome of anything in here is the request we sent before
        caching existed."""
        if not cache:
            return None, None, 0
        if has_loaded_tools(tools):
            # A pass after an emulated tool_search declares tools the base
            # prefix entry does not hold, and a request may not reference a
            # cache AND carry its own tools (probe-verified 400). Send this
            # pass with the prefix inline rather than create an entry per
            # loaded combination; the base entry is untouched.
            return None, None, 0
        try:
            import config
            if not (getattr(config, "PROMPT_CACHE_ENABLED", False)
                    and getattr(config, "GEMINI_EXPLICIT_CACHE_ENABLED", False)):
                return None, None, 0
            from google.genai import types
            from llm.gemini_cache import prefix_key, CACHE_DISPLAY_NAME
            system_instruction, decls, config_tools, tool_config = self._prefix_parts(
                system_prompt, tools, enable_web_search)
            key = prefix_key(use_model, system_instruction, decls, enable_web_search)
            ttl = int(getattr(config, "GEMINI_EXPLICIT_CACHE_TTL_SECONDS", 3600))

            def make_config():
                kw: Dict[str, Any] = {
                    "ttl": f"{ttl}s",
                    "display_name": CACHE_DISPLAY_NAME,
                    "system_instruction": system_instruction,
                }
                if config_tools:
                    kw["tools"] = config_tools
                if tool_config is not None:
                    kw["tool_config"] = tool_config
                return types.CreateCachedContentConfig(**kw)

            name, created = self._get_prefix_cache(ttl).get_or_create(
                self._get_client(), use_model, key, make_config)
            return name, key, created
        except Exception as e:  # noqa: BLE001 — caching must never cost a reply
            log_warning(f"Gemini prefix cache skipped ({type(e).__name__}: "
                        f"{str(e)[:160]}); sending uncached")
            return None, None, 0

    def _retry_uncached(self, cache_key: Optional[str], exc: Exception) -> bool:
        """Whether a failed CACHED request should be re-sent without the cache.
        Transient failures (overloaded, rate-limited, 5xx, timeout, connection)
        are not the cache's doing — they propagate so the router's model
        failover handles them as before. Anything else (400/403/404 on the
        cached_content reference: expired, deleted, wrong project) drops the
        entry so the next turn recreates it, and says "retry plain"."""
        err = classify_error(exc)
        if err in GEMINI_TRANSIENT_ERRORS:
            return False
        log_warning(f"Gemini cached request failed ({err}): {str(exc)[:160]} "
                    f"— dropping the cache entry and retrying uncached")
        if self._prefix_cache is not None:
            self._prefix_cache.invalidate(cache_key)
        return True

    @staticmethod
    def _open_stream(client: Any, model: str, contents: Any, config: Any):
        """Start a streamed request and pull its FIRST chunk before returning,
        so a request the API rejects outright (a cached_content reference
        that is gone, a 400 on the prefix) raises HERE — before anything has
        reached the user — where chat_stream can still fall back to an
        uncached request. The rest of the stream is chained behind that
        chunk untouched; an empty stream is returned as an empty iterator."""
        it = iter(client.models.generate_content_stream(
            model=model, contents=contents, config=config))
        try:
            first = next(it)
        except StopIteration:
            return iter(())
        return itertools.chain((first,), it)

    def _build_config(self, system_prompt: Optional[str], max_tokens: Optional[int],
                      temperature: Optional[float], tools: Optional[List[Dict[str, Any]]],
                      model: Optional[str] = None, effort: Optional[str] = None,
                      enable_web_search: bool = False,
                      cached_content: Optional[str] = None):
        """Assemble a GenerateContentConfig from translated pieces.

        cached_content: the name of a live prefix entry (conversation turns
        with the explicit cache on). When set, the prefix pieces are omitted
        from the request — they live in the entry.

        temperature=None means "send no temperature": the Gemini 3 migration
        guide (cookbook quickstarts/Get_started.ipynb, "Migrating from Gemini
        2.5") says to drop explicit temperatures, especially low ones meant
        for determinism, and use the model default of 1.0 to avoid looping
        and degraded performance on complex tasks. Agentic callers (the
        browser delegate) pass None for exactly that reason.
        """
        from google.genai import types
        kwargs: Dict[str, Any] = {
            "max_output_tokens": max_tokens or self.max_tokens,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if cached_content:
            # Conversation turn with a live prefix entry: the system
            # instruction, tools, and tool_config are INSIDE the cache, and
            # the API rejects a request that carries them again (probe-
            # verified 2026-09-03). Only per-request knobs go here.
            kwargs["cached_content"] = cached_content
            # Client-side only (the SDK never serializes it — verified in
            # _GenerateContentConfig_to_mldev), so it cannot trip the
            # exclusivity rule; it keeps the SDK's AFC loop and its once-per-
            # process warning out of a path where WE drive the tool loop.
            kwargs["automatic_function_calling"] = (
                types.AutomaticFunctionCallingConfig(disable=True))
        else:
            system_instruction, decls, config_tools, tool_config = self._prefix_parts(
                system_prompt, tools, enable_web_search)
            kwargs["system_instruction"] = system_instruction
            if config_tools:
                kwargs["tools"] = config_tools
                # We drive the tool loop ourselves; the SDK's automatic function
                # calling can't execute dict declarations anyway and warns loudly.
                kwargs["automatic_function_calling"] = (
                    types.AutomaticFunctionCallingConfig(disable=True))
            if tool_config is not None:
                kwargs["tool_config"] = tool_config
        # Reasoning effort -> thinking_level, only for (model, level) pairs the
        # caps table maps (live-verified). None -> omit thinking_config and let
        # the model use its dynamic default. include_thoughts asks for thought
        # SUMMARIES (probe-verified on both models), which extract_response_parts
        # routes into thinking_text for the UI reasoning panel.
        level = thinking_level_for_effort(_get_model_caps(model or self.model), effort)
        if level is not None:
            kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=level, include_thoughts=True)
        return types.GenerateContentConfig(**kwargs)

    def chat(self, messages: List[Dict[str, Any]], system_prompt: Optional[str] = None,
             max_tokens: Optional[int] = None, temperature: Optional[float] = 0.7,
             tools: Optional[List[Dict[str, Any]]] = None,
             model: Optional[str] = None,
             # `effort` maps to thinking_level via the caps table;
             # `enable_web_search` attaches native google_search grounding
             # (router gates it on the daily budget). Remaining Anthropic-
             # specific knobs (thinking budget, per-request search caps) are
             # accepted for router signature-compatibility and ignored —
             # no-ops, not errors.
             effort: Optional[str] = None, enable_web_search: bool = False,
             thinking_enabled: bool = False,
             thinking_budget_tokens: Optional[int] = None,
             # `cache`: the router's "this is a conversation turn" hint — the
             # only requests that use the explicit prefix cache. Default off,
             # so every other caller (pulses, delegation, scripts) is uncached.
             cache: bool = False, **_ignored) -> GeminiResponse:
        """Non-streaming generation. Returns a GeminiResponse the router maps."""
        use_model = model or self.model
        if not self.api_key:
            return GeminiResponse(text="", input_tokens=0, output_tokens=0,
                                  success=False, error="GEMINI_API_KEY not configured",
                                  error_type="auth_error")
        try:
            client = self._get_client()
            contents = gemini_contents_from_messages(messages)
            cache_name, cache_key, created = self._resolve_cache(
                use_model, system_prompt, tools, enable_web_search, cache)
            config = self._build_config(system_prompt, max_tokens, temperature,
                                        tools, model=use_model, effort=effort,
                                        enable_web_search=enable_web_search,
                                        cached_content=cache_name)
            try:
                resp = client.models.generate_content(
                    model=use_model, contents=contents, config=config)
            except Exception as e:
                if cache_name is None or not self._retry_uncached(cache_key, e):
                    raise
                cache_name = None
                config = self._build_config(system_prompt, max_tokens, temperature,
                                            tools, model=use_model, effort=effort,
                                            enable_web_search=enable_web_search)
                resp = client.models.generate_content(
                    model=use_model, contents=contents, config=config)

            # #8: detect a safety/policy block BEFORE touching resp.text (which
            # can raise when blocked). Surface a clear, classified failure rather
            # than a silent empty reply. error_type "output_content_filter"
            # matches the Anthropic vocabulary so downstream handling is shared.
            blocked = safety_block_reason(resp)
            if blocked:
                log_warning(f"Gemini response withheld by safety: {blocked}")
                return GeminiResponse(
                    text="", input_tokens=0, output_tokens=0, success=False,
                    error=f"Gemini content blocked: {blocked}",
                    error_type="output_content_filter")

            # Walk parts directly: resp.text warns with function_call parts
            # present, and resp.function_calls drops thought signatures.
            text, thinking, calls = extract_response_parts(resp)
            if not text and not calls:
                detail = describe_empty_response(resp)
                # MALFORMED_FUNCTION_CALL -> retryable error (failover handles
                # it); other empty shapes are log-only until diagnostics show
                # a pattern worth classifying.
                err = empty_response_error_type(resp)
                if err:
                    log_warning(f"Gemini empty response classified {err}: {detail}")
                    return GeminiResponse(
                        text="", input_tokens=0, output_tokens=0, success=False,
                        error=f"Gemini returned an empty candidate ({detail})",
                        error_type=err)
                log_warning(f"Gemini returned an empty response: {detail}")
            raw_content, tool_calls = build_raw_content(text, calls)

            # Cache measurement: tokens_in is
            # the uncached remainder, cached is what Google served from its
            # implicit cache. Logged on every request so misses are visible.
            tokens_in, tokens_out, cached = split_usage(
                getattr(resp, "usage_metadata", None))
            log_cache_ratio(tokens_in, cached, created, explicit=cache_name is not None)

            searches_used, citations, search_details = extract_grounding(resp, text)
            return GeminiResponse(
                text=text, input_tokens=tokens_in, output_tokens=tokens_out,
                success=True,
                stop_reason="tool_use" if tool_calls else "end_turn",
                tool_calls=tool_calls, raw_content=raw_content,
                thinking_text=thinking,
                web_searches_used=searches_used, citations=citations,
                server_tool_details=search_details,
                cache_read_input_tokens=cached,
                cache_creation_input_tokens=created)
        except Exception as e:
            error_type = classify_error(e)
            log_error(f"Gemini chat error ({error_type}): {e}")
            return GeminiResponse(text="", input_tokens=0, output_tokens=0,
                                  success=False, error=str(e), error_type=error_type)

    def chat_stream(self, messages: List[Dict[str, Any]],
                    system_prompt: Optional[str] = None,
                    max_tokens: Optional[int] = None,
                    temperature: Optional[float] = 0.7,
                    tools: Optional[List[Dict[str, Any]]] = None,
                    model: Optional[str] = None, effort: Optional[str] = None,
                    enable_web_search: bool = False,
                    thinking_enabled: bool = False,
                    thinking_budget_tokens: Optional[int] = None,
                    cache: bool = False, **_ignored
                    ) -> Generator[Tuple[str, StreamingState], None, None]:
        """Streaming generation, yielding (text_chunk, StreamingState) like the
        Anthropic client so the router's stream loop / failover / UI phase
        rendering all work unchanged. On error the final state carries
        stop_reason="error" + _error_type/_error_message for router failover."""
        use_model = model or self.model
        state = StreamingState()
        # Stamp the model actually being called (failover retries call this
        # again with the alternate model, so attribution stays truthful).
        state.model = use_model
        if not self.api_key:
            state.stop_reason = "error"
            state._error_type = "auth_error"
            state._error_message = "GEMINI_API_KEY not configured"
            yield ("", state)
            return
        try:
            client = self._get_client()
            contents = gemini_contents_from_messages(messages)
            cache_name, cache_key, created = self._resolve_cache(
                use_model, system_prompt, tools, enable_web_search, cache)
            state.cache_creation_input_tokens = created
            config = self._build_config(system_prompt, max_tokens, temperature,
                                        tools, model=use_model, effort=effort,
                                        enable_web_search=enable_web_search,
                                        cached_content=cache_name)
            try:
                stream = self._open_stream(client, use_model, contents, config)
            except Exception as e:
                if cache_name is None or not self._retry_uncached(cache_key, e):
                    raise
                cache_name = None
                config = self._build_config(system_prompt, max_tokens, temperature,
                                            tools, model=use_model, effort=effort,
                                            enable_web_search=enable_web_search)
                stream = self._open_stream(client, use_model, contents, config)

            state._set_phase(StreamPhase.RESPONDING)
            calls: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
            content_yielded = False
            safety_reason = None
            last_chunk = None
            grounded_chunk = None  # last chunk carrying grounding metadata
            for chunk in stream:
                last_chunk = chunk
                gm_cands = getattr(chunk, "candidates", None) or []
                if gm_cands and getattr(gm_cands[0], "grounding_metadata", None) is not None:
                    grounded_chunk = chunk
                    # Best-effort WEB_SEARCH phase: only meaningful if the
                    # metadata precedes the answer text.
                    if not content_yielded and state.phase != StreamPhase.WEB_SEARCH:
                        state._set_phase(StreamPhase.WEB_SEARCH)
                        yield ("", state)
                # #8: note a safety block on this chunk (don't break — let the
                # stream drain, then decide based on whether anything reached
                # the user).
                safety_reason = safety_reason or safety_block_reason(chunk)
                # Token usage: chunks carry cumulative usage_metadata (often
                # only the final chunk). Latest non-zero values win, so the
                # terminal state reports real token counts instead of 0.
                usage = getattr(chunk, "usage_metadata", None)
                if usage is not None:
                    uncached, out, cached = split_usage(usage)
                    if uncached or cached:
                        state.input_tokens = uncached
                        state.cache_read_input_tokens = cached
                    if out:
                        state.output_tokens = out
                # Walk chunk parts directly (same rationale as chat()): text
                # deltas plus function calls WITH their thought signatures.
                chunk_text, chunk_thinking, chunk_calls = extract_response_parts(chunk)
                if chunk_thinking:
                    # Thought-summary deltas: surface the THINKING phase in the
                    # process panel while the model reasons (before any answer
                    # text), and accumulate for the reasoning display.
                    state.thinking_text += chunk_thinking
                    if not content_yielded and state.phase != StreamPhase.THINKING:
                        state._set_phase(StreamPhase.THINKING)
                        yield ("", state)
                if chunk_text:
                    if state.phase != StreamPhase.RESPONDING:
                        state._set_phase(StreamPhase.RESPONDING)
                    state.text += chunk_text
                    content_yielded = True
                    yield (chunk_text, state)
                calls.extend(chunk_calls)

            # Safety block before any content reached the user -> classified
            # error (router can't recover mid-stream, but the engine reports it
            # instead of showing a blank reply). If content already streamed, we
            # keep the partial text and finish normally.
            if safety_reason and not content_yielded and not calls:
                state.stop_reason = "error"
                state._error_type = "output_content_filter"
                state._error_message = f"Gemini content blocked: {safety_reason}"
                yield ("", state)
                return

            if not state.text and not calls:
                detail = (describe_empty_response(last_chunk)
                          if last_chunk is not None else "no chunks")
                # MALFORMED_FUNCTION_CALL -> classified error so the router's
                # stream failover engages (see chat() for rationale).
                err = (empty_response_error_type(last_chunk)
                       if last_chunk is not None else None)
                if err:
                    log_warning(f"Gemini stream empty, classified {err}: {detail}")
                    state.stop_reason = "error"
                    state._error_type = err
                    state._error_message = f"Gemini returned an empty candidate ({detail})"
                    yield ("", state)
                    return
                log_warning(f"Gemini stream ended empty: {detail}")
            log_cache_ratio(state.input_tokens, state.cache_read_input_tokens,
                            state.cache_creation_input_tokens,
                            explicit=cache_name is not None)

            if grounded_chunk is not None:
                searches_used, citations, search_details = extract_grounding(
                    grounded_chunk, state.text)
                state.web_searches_used = searches_used
                state.citations = citations
                state.server_tool_details = search_details

            raw_content, tool_calls = build_raw_content(state.text, calls)
            state.raw_content = raw_content
            state.tool_calls = tool_calls
            state.stop_reason = "tool_use" if tool_calls else "end_turn"
            if tool_calls:
                state._set_phase(StreamPhase.TOOL_USE)
            state._set_phase(StreamPhase.COMPLETE)
            yield ("", state)
        except Exception as e:
            error_type = classify_error(e)
            log_error(f"Gemini stream error ({error_type}): {e}")
            state.stop_reason = "error"
            state._error_type = error_type
            state._error_message = str(e)
            yield ("", state)


# Global client instance (mirrors get_anthropic_client()).
_gemini_client: Optional[GeminiClient] = None


def get_gemini_client() -> GeminiClient:
    """Get the global Gemini client instance."""
    global _gemini_client
    if _gemini_client is None:
        from config import GEMINI_API_KEY, GEMINI_MODEL, GEMINI_MAX_TOKENS
        _gemini_client = GeminiClient(
            api_key=GEMINI_API_KEY, model=GEMINI_MODEL, max_tokens=GEMINI_MAX_TOKENS)
    return _gemini_client
