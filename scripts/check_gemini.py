#!/usr/bin/env python3
"""
Pattern Project - Gemini Live Smoke Test

Fires a few tiny REAL requests at the Gemini API to verify the integration the
offline suite cannot reach. tests/test_gemini_translation.py proves the pure
Anthropic<->Gemini translation is self-consistent; THIS proves the google-genai
SDK actually accepts what we send and returns what we parse.

It exercises the six integration surfaces, in rough risk order (every check
exists because something real broke or could break there):

  1. Non-streaming chat()         -> generate_content, contents-as-dicts,
                                     usage metadata.
  2. Streaming chat_stream()      -> chunk parsing, terminal StreamingState.
  3. Tool round-trip (2 calls)    -> schema translation, function_call parsing,
                                     synthesized IDs, thought-signature replay,
                                     function_response role "user".
  4. Effort levels                -> every advertised level's thinking_level
                                     mapping + thought summaries.
  5. Tool-result image            -> inline_data delivery to the model's
                                     vision + the dummy-signature fallback.
  6. Search grounding             -> native google_search mixed with the
                                     function toolset (tool_config opt-in),
                                     grounding-metadata citation mapping.

A FAIL here is real (the SDK rejected our request or we mis-parsed the
response). A transient error (overloaded / rate-limited / timeout) is reported
as a warning — rerun for those.

Cost: ~a dozen minimal requests per model. Cents of real tokens.

Usage:
    python scripts/check_gemini.py                      # default: GEMINI_MODEL_FLASH
    python scripts/check_gemini.py --model gemini-3.1-pro-preview
    python scripts/check_gemini.py --model gemini-4-argon --probe-thinking
    python scripts/check_gemini.py --model gemini-4-hydrogen --probe-thinking
    python scripts/check_gemini.py --model gemini-4-neon --probe-thinking
    python scripts/check_gemini.py --both               # test both GA models
    python scripts/check_gemini.py --max-tokens 256
    python scripts/check_gemini.py --list-models        # fix a 404'ing model ID
    python scripts/check_gemini.py --probe-thinking     # effort-dial groundwork
    python scripts/check_gemini.py --probe-cache        # explicit-cache go/no-go
    python scripts/check_gemini.py --probe-computer-use # computer-use groundwork

Before any of that, an offline CAPS PROVENANCE gate reads the `verified` stamp
in llm/gemini_client._GEMINI_CAPS and fails on any model whose effort ladder has
never been probed against this key (or that has no caps entry at all). The live
checks cannot cover this themselves: they only ever send levels the caps table
already contains, so an unprobed ladder looks self-consistent right up until the
API rejects it — a model bump can ship a table copied from the docs while this
script prints "All checks passed".

Exit code is 0 when every (non-transient) check passes AND every model under
test has a probed ladder; 1 otherwise.
"""

import argparse
import sys
from pathlib import Path

# Make the project root importable when run as a standalone script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

import config
from llm.gemini_client import (
    GeminiClient, caps_provenance, describe_caps_provenance)

# error_types that mean "rerun, not a real break" (mirrors check_model_effort).
TRANSIENT = {"overloaded", "rate_limited", "server_error", "timeout", "connection_error"}

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
GLYPH = {PASS: "✓", FAIL: "✗", WARN: "~"}

# A tool the model cannot satisfy from its own knowledge, so it is forced to
# call it — making the round-trip deterministic rather than relying on the model
# choosing to use an optional tool.
BALANCE_TOOL = {
    "name": "get_account_balance",
    "description": ("Return the current account balance for a user ID. You have "
                    "no other way to know balances — you MUST call this tool."),
    "input_schema": {
        "type": "object",
        "properties": {"user_id": {"type": "string", "description": "The user ID"}},
        "required": ["user_id"],
    },
}


def _status_for_failed(resp) -> str:
    """A failed response is transient (WARN) or a real break (FAIL)."""
    return WARN if getattr(resp, "error_type", None) in TRANSIENT else FAIL


def check_nonstreaming(client: GeminiClient, model: str, max_tokens: int):
    """Test 1: a plain non-streaming generation returns text."""
    resp = client.chat(
        messages=[{"role": "user", "content": "Reply with exactly: ok"}],
        max_tokens=max_tokens, model=model,
    )
    if not resp.success:
        return _status_for_failed(resp), f"{resp.error_type}: {(resp.error or '')[:140]}"
    if not (resp.text or "").strip():
        return FAIL, "success but empty text"
    return PASS, f"text={resp.text.strip()[:40]!r} tokens={resp.input_tokens}/{resp.output_tokens}"


def check_streaming(client: GeminiClient, model: str, max_tokens: int):
    """Test 2: streaming yields text chunks and a non-error final state."""
    chunks = 0
    text = ""
    final = None
    for chunk, state in client.chat_stream(
        messages=[{"role": "user", "content": "Count from 1 to 5, one number per line."}],
        max_tokens=max_tokens, model=model,
    ):
        final = state
        if chunk:
            chunks += 1
            text += chunk
    if final is not None and final.stop_reason == "error":
        et = getattr(final, "_error_type", None)
        status = WARN if et in TRANSIENT else FAIL
        return status, f"{et}: {getattr(final, '_error_message', '')[:140]}"
    if chunks == 0:
        return FAIL, "stream produced no text chunks"
    return PASS, f"{chunks} chunks, {len(text)} chars"


def check_tool_round_trip(client: GeminiClient, model: str, max_tokens: int):
    """Test 3: the model calls a forced tool, we feed a result back, and the
    model uses it. Exercises schema translation, function-call parsing, the
    synthesized ID, and inbound assistant-tool_use + tool_result translation."""
    # Pass 1 — expect a tool call.
    r1 = client.chat(
        messages=[{"role": "user",
                   "content": "What is the account balance for user 'abc123'? Use the tool."}],
        tools=[BALANCE_TOOL], max_tokens=max_tokens, model=model,
    )
    if not r1.success:
        return _status_for_failed(r1), f"pass1 {r1.error_type}: {(r1.error or '')[:120]}"
    if not r1.tool_calls:
        return FAIL, f"pass1 produced no tool call (text={r1.text.strip()[:80]!r})"
    tc = r1.tool_calls[0]
    if tc.name != "get_account_balance":
        return FAIL, f"pass1 called unexpected tool: {tc.name!r}"

    # Pass 2 — feed the result back (Anthropic-shaped history) and expect the
    # model to report it. The magic number 42 must survive the round-trip.
    history = [
        {"role": "user",
         "content": "What is the account balance for user 'abc123'? Use the tool."},
        {"role": "assistant", "content": r1.raw_content},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tc.id, "content": "balance: $42.00"}]},
    ]
    r2 = client.chat(messages=history, tools=[BALANCE_TOOL],
                     max_tokens=max_tokens, model=model)
    if not r2.success:
        return _status_for_failed(r2), f"pass2 {r2.error_type}: {(r2.error or '')[:120]}"
    if "42" not in (r2.text or ""):
        return FAIL, (f"pass2 did not echo the tool result; "
                      f"call_id={tc.id} text={r2.text.strip()[:100]!r}")
    return PASS, f"called {tc.name}({tc.input}); final mentioned 42"


def check_effort_levels(client: GeminiClient, model: str, max_tokens: int):
    """Test 4: every effort level advertised to the UI round-trips through
    chat() — i.e. its thinking_level mapping (and include_thoughts) is
    accepted live. Output budget floored at 1024: thinking tokens count
    against it, and a tiny cap fakes a rejection as an empty reply."""
    from llm.gemini_client import get_model_effort_capabilities
    levels = get_model_effort_capabilities(model)["effort_levels"]
    if not levels:
        return PASS, "no effort levels advertised (nothing to send)"
    budget = max(1024, max_tokens)
    results = []
    for lvl in levels:
        resp = client.chat(
            messages=[{"role": "user", "content": "Reply with exactly: ok"}],
            max_tokens=budget, model=model, effort=lvl,
        )
        if not resp.success:
            return (_status_for_failed(resp),
                    f"effort={lvl}: {resp.error_type}: {(resp.error or '')[:100]}")
        thoughts = "+thoughts" if resp.thinking_text else ""
        results.append(f"{lvl}✓{thoughts}")
    return PASS, " ".join(results)


def _png(width: int, height: int, pixel: bytes) -> bytes:
    """A solid-color PNG built deterministically (no magic base64 blob)."""
    import struct
    import zlib

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    raw = (b"\x00" + pixel * width) * height                      # filter 0 per row
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _tiny_red_png_b64() -> str:
    """A 1x1 pure-red PNG, base64'd for an Anthropic-shaped image block."""
    import base64
    return base64.b64encode(_png(1, 1, b"\xff\x00\x00")).decode("ascii")


def _blank_screenshot_png() -> bytes:
    """A blank 1280x720 white frame — stands in for a fresh browser viewport.

    Matches the delegate's real viewport (agency/tools/browser/engine.py) so
    the probe exercises the frame size the computer-use loop would actually
    send. Uniform color, so it compresses to a couple of KB."""
    return _png(1280, 720, b"\xff\xff\xff")


def check_tool_result_image(client: GeminiClient, model: str, max_tokens: int):
    """Test 5: an image inside a tool_result reaches the model's eyes — it
    must name the color of a 1x1 red PNG returned by a synthetic screenshot
    tool. Side effect worth having: the fabricated tool_use ID has no stored
    thought signature, so this also live-exercises the documented dummy-
    signature fallback for foreign function calls."""
    tool = {"name": "capture_screenshot", "description": "Capture the screen.",
            "input_schema": {"type": "object", "properties": {}}}
    history = [
        {"role": "user",
         "content": "Capture the screen with the tool, then tell me the "
                    "dominant color of the screenshot in one word."},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "gtool_img_check",
             "name": "capture_screenshot", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "gtool_img_check", "content": [
                {"type": "text", "text": "screenshot captured"},
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png",
                    "data": _tiny_red_png_b64()}},
            ]}]},
    ]
    resp = client.chat(messages=history, tools=[tool],
                       max_tokens=max(1024, max_tokens), model=model)
    if not resp.success:
        return _status_for_failed(resp), f"{resp.error_type}: {(resp.error or '')[:120]}"
    if "red" not in (resp.text or "").lower():
        return FAIL, f"did not identify the red pixel: {resp.text.strip()[:80]!r}"
    return PASS, f"identified the color: {resp.text.strip()[:40]!r}"


def check_search_grounding(client: GeminiClient, model: str, max_tokens: int):
    """Test 6: native google_search grounding ALONGSIDE the function toolset —
    the exact mixing Gemini historically rejected and Gemini 3 documents as
    supported. Sends a question only the live web can answer with BALANCE_TOOL
    also declared; passes when the reply is grounded (metadata present,
    citations mapped) and no function call was faked. A 400 here means mixing
    is NOT supported on this model and a sub-request fallback strategy is
    needed instead."""
    resp = client.chat(
        messages=[{"role": "user",
                   "content": "What is today's date and one current news headline? "
                              "Use Google Search to check."}],
        tools=[BALANCE_TOOL], max_tokens=max(1024, max_tokens), model=model,
        enable_web_search=True,
    )
    if not resp.success:
        return _status_for_failed(resp), f"{resp.error_type}: {(resp.error or '')[:120]}"
    if resp.tool_calls:
        return FAIL, f"called a function instead of searching: {resp.tool_calls[0].name}"
    if not (resp.text or "").strip():
        return FAIL, "grounded request returned no text"
    if resp.web_searches_used < 1 or not resp.citations:
        return FAIL, (f"no grounding evidence (searches={resp.web_searches_used}, "
                      f"citations={len(resp.citations)}) — text={resp.text.strip()[:60]!r}")
    first = resp.citations[0]
    return PASS, (f"{resp.web_searches_used} search(es), {len(resp.citations)} "
                  f"source(s), first: {first.title[:30]!r}")


CHECKS = [
    ("non-streaming chat", check_nonstreaming),
    ("streaming chat", check_streaming),
    ("tool round-trip", check_tool_round_trip),
    ("effort levels", check_effort_levels),
    ("tool-result image", check_tool_result_image),
    ("search grounding", check_search_grounding),
]


def probe_thinking(models, max_tokens: int) -> int:
    """Probe which thinking-config variants each model ACCEPTS. Sends one
    tiny request per (model, variant); a variant is
    accepted if the request returns 200 with text. Prints per-variant results
    plus whether thought summaries came back (include_thoughts), so the
    accepted set can be copied into _GEMINI_CAPS['thinking_levels'].

    max_output_tokens is floored at 1024 here: thinking tokens count against
    the output budget, and a tiny cap yields empty MAX_TOKENS responses that
    would look like rejections."""
    from google import genai
    from google.genai import types as gtypes

    # Casing per the official cookbook (Get_started_thinking.ipynb): the SDK
    # documents "Minimal"/"Low"/"Medium"/"High" (or the ThinkingLevel enum).
    # thinking_budget is legacy/deprecated on 3.x — probed anyway so the API
    # itself tells us. Pro models reportedly can't disable thinking, so
    # Minimal may reject on Pro; that's signal, not a probe bug.
    # XHIGH is documented for gemini-4-hydrogen and gemini-4-neon only, so a
    # rejection on any other model is the expected answer. It is spelled as the wire enum, the
    # exact string _GEMINI_CAPS sends: an SDK without ThinkingLevel.XHIGH
    # passes an unknown level through verbatim instead of upper-casing it.
    variants = [
        ("thinking_level=Minimal", {"thinking_level": "Minimal"}),
        ("thinking_level=Low", {"thinking_level": "Low"}),
        ("thinking_level=Medium", {"thinking_level": "Medium"}),
        ("thinking_level=High", {"thinking_level": "High"}),
        ("thinking_level=XHIGH", {"thinking_level": "XHIGH"}),
        ("thinking_budget=0", {"thinking_budget": 0}),
        ("thinking_budget=1024", {"thinking_budget": 1024}),
        ("High+include_thoughts", {"thinking_level": "High", "include_thoughts": True}),
    ]
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    budget = max(1024, max_tokens)
    any_fail = False
    for model in models:
        print(f"\n=== {model} ===")
        for label, kw in variants:
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents="Reply with exactly: ok",
                    config=gtypes.GenerateContentConfig(
                        max_output_tokens=budget,
                        thinking_config=gtypes.ThinkingConfig(**kw)),
                )
                text = ""
                thoughts = False
                for cand in (getattr(resp, "candidates", None) or [])[:1]:
                    parts = getattr(getattr(cand, "content", None), "parts", None) or []
                    for p in parts:
                        if getattr(p, "thought", False):
                            thoughts = True
                        elif getattr(p, "text", None):
                            text += p.text
                extra = " +thought summaries" if thoughts else ""
                print(f"  ✓ {label:<24} text={text.strip()[:20]!r}{extra}")
            except Exception as e:
                any_fail = True
                print(f"  ✗ {label:<24} {type(e).__name__}: {str(e)[:110]}")
    print("\nThe accepted variants become the thinking_levels mapping in "
          "llm/gemini_client._GEMINI_CAPS.")
    return 1 if any_fail else 0


def _synthetic_system_instruction(target_chars: int = 24_000) -> str:
    """A system instruction big enough to clear any documented explicit-cache
    minimum (1024 tokens on 2.5 Flash, 4096 on 2.5 Pro; 3.x unverified —
    the probe prints the created cache's token count so the real floor can
    be read off the failure, if any). Numbered paragraphs, not one repeated
    line, so the count is honest. ~24k chars ≈ 6k tokens, in the range of
    a real conversation prefix (tiers 1+2 + tools)."""
    para = ("You are a careful assistant for a small team. When asked a "
            "question, answer plainly, cite the tool you used if any, and "
            "never claim to have checked something you did not check. ")
    out, i = [], 0
    while sum(len(x) for x in out) < target_chars:
        i += 1
        out.append(f"[section {i}] {para}")
    return "\n".join(out)


def _usage_counts(resp) -> tuple:
    """(prompt_token_count, cached_content_token_count) off a response."""
    u = getattr(resp, "usage_metadata", None)
    return ((getattr(u, "prompt_token_count", 0) or 0) if u else 0,
            (getattr(u, "cached_content_token_count", 0) or 0) if u else 0)


def probe_cache(models, max_tokens: int) -> int:
    """Live go/no-go for EXPLICIT context caching on conversation turns.
    The design puts the entire stable prefix —
    system instruction, web-tools notice, function declarations, and (when
    grounding is on) the google_search tool plus its tool_config — inside one
    cachedContents object, and sends requests that reference it WITHOUT their
    own system_instruction/tools. Nothing offline can prove the API accepts
    that combination on these models; two earlier tool-mixing 400s in
    llm/gemini_client.py are exactly this risk class. So, per model:

      1. min-size    create a ~300-token cache; EXPECTED to be rejected, and
                     the error text names this model's minimum (informational).
      2. tools       create system_instruction + function tools (~6k tokens);
                     generate through it with thinking on; require
                     cached_content_token_count > 0; then force a function
                     call THROUGH the cache to prove cached tools reach the
                     model.
      3. grounding   same, plus google_search + tool_config in the cache;
                     require a grounded answer.
      4. exclusivity generate with cached_content AND request-level tools;
                     report whether the API rejects it (the docs say it
                     must — this tells us if the split has to be strict).

    Caches are created with a 5-minute TTL and deleted on the way out, so a
    crash leaves at most minutes of storage. Cost: a handful of ~6k-token
    creates + tiny generates per model — cents.

    Exit 0 only if steps 2 and 3 pass on every model; 1 otherwise."""
    from google import genai
    from google.genai import types as gtypes
    from llm.gemini_client import gemini_tool_declarations, GEMINI_WEB_TOOLS_NOTICE

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    budget = max(1024, max_tokens)
    system_big = _synthetic_system_instruction() + "\n\n" + GEMINI_WEB_TOOLS_NOTICE
    decls = [gtypes.FunctionDeclaration(**d)
             for d in gemini_tool_declarations([BALANCE_TOOL])]
    fn_tool = gtypes.Tool(function_declarations=decls)
    thinking = gtypes.ThinkingConfig(thinking_level="Low", include_thoughts=True)

    def create(model, label, **cfg):
        cache = client.caches.create(
            model=model,
            config=gtypes.CreateCachedContentConfig(
                ttl="300s", display_name=f"pattern-probe-{label}", **cfg))
        tokens = getattr(getattr(cache, "usage_metadata", None),
                         "total_token_count", None)
        return cache, tokens

    def gen(model, cache_name, prompt, **extra):
        return client.models.generate_content(
            model=model, contents=prompt,
            config=gtypes.GenerateContentConfig(
                cached_content=cache_name, max_output_tokens=budget,
                thinking_config=thinking, **extra))

    any_fail = False
    for model in models:
        print(f"\n=== {model} ===")

        # 1. min-size (expected rejection; the message carries the floor)
        try:
            cache, tokens = create(model, "min",
                                   system_instruction=_synthetic_system_instruction(1_200))
            client.caches.delete(name=cache.name)
            print(f"  ~ min-size            ACCEPTED at {tokens} tokens (no floor hit)")
        except Exception as e:
            print(f"  ✓ min-size            rejected as expected: "
                  f"{type(e).__name__}: {str(e)[:140]}")

        # 2. system + function tools, then a forced call through the cache
        cache = None
        try:
            cache, tokens = create(model, "tools",
                                   system_instruction=system_big, tools=[fn_tool])
            resp = gen(model, cache.name, "Reply with exactly: ok")
            prompt_n, cached_n = _usage_counts(resp)
            if cached_n <= 0:
                any_fail = True
                print(f"  ✗ tools               cache of {tokens} tokens created but "
                      f"cached_content_token_count={cached_n} (prompt={prompt_n})")
            else:
                print(f"  ✓ tools               cache={tokens} tokens, served "
                      f"{cached_n}/{prompt_n} of prompt from cache, "
                      f"text={(resp.text or '').strip()[:12]!r}")
            resp = gen(model, cache.name, "What is the account balance for user 42?")
            calls = [p.function_call for c in (resp.candidates or [])[:1]
                     for p in (c.content.parts or []) if getattr(p, "function_call", None)]
            if calls and calls[0].name == BALANCE_TOOL["name"]:
                print(f"  ✓ cached tool call    model called {calls[0].name} via the cache")
            else:
                any_fail = True
                print(f"  ✗ cached tool call    no function_call through the cache "
                      f"(text={(resp.text or '').strip()[:60]!r})")

            # 4. exclusivity: request-level tools alongside cached_content
            try:
                gen(model, cache.name, "Reply with exactly: ok", tools=[fn_tool])
                print("  ~ exclusivity         API ACCEPTED request tools alongside "
                      "cached_content (docs say it should not)")
            except Exception as e:
                print(f"  ✓ exclusivity         rejected as documented: "
                      f"{type(e).__name__}: {str(e)[:110]}")
        except Exception as e:
            any_fail = True
            print(f"  ✗ tools               {type(e).__name__}: {str(e)[:160]}")
        finally:
            if cache is not None:
                try:
                    client.caches.delete(name=cache.name)
                except Exception as e:
                    print(f"  ~ cleanup             delete failed (expires in 5m): {e}")

        # 3. system + function tools + google_search + tool_config
        cache = None
        try:
            cache, tokens = create(
                model, "grounding", system_instruction=system_big,
                tools=[fn_tool, gtypes.Tool(google_search=gtypes.GoogleSearch())],
                tool_config=gtypes.ToolConfig(include_server_side_tool_invocations=True))
            resp = gen(model, cache.name,
                       "What is today's date and one current news headline? "
                       "Use Google Search to check.")
            prompt_n, cached_n = _usage_counts(resp)
            cands = resp.candidates or []
            grounded = bool(cands and getattr(cands[0], "grounding_metadata", None)
                            and getattr(cands[0].grounding_metadata,
                                        "web_search_queries", None))
            if cached_n > 0 and grounded:
                print(f"  ✓ grounding           cache={tokens} tokens, served "
                      f"{cached_n}/{prompt_n}, grounded answer")
            else:
                any_fail = True
                print(f"  ✗ grounding           cached={cached_n}/{prompt_n}, "
                      f"grounded={grounded}, text={(resp.text or '').strip()[:60]!r}")
        except Exception as e:
            any_fail = True
            print(f"  ✗ grounding           {type(e).__name__}: {str(e)[:160]}")
        finally:
            if cache is not None:
                try:
                    client.caches.delete(name=cache.name)
                except Exception as e:
                    print(f"  ~ cleanup             delete failed (expires in 5m): {e}")

    print("\n✓ on 'tools', 'cached tool call' and 'grounding' for every model "
          "is the go signal for\nexplicit caching (llm/gemini_cache.py) on "
          "that model.")
    return 1 if any_fail else 0


def probe_computer_use(models, max_tokens: int) -> int:
    """Probe whether a model accepts the built-in `computer_use` tool, and
    report the action vocabulary it answers with.

    Groundwork for running the browser delegate on screenshots + coordinates
    instead of ARIA snapshots. It is deliberately a PROBE, not a check: the
    request shape it sends is one llm/gemini_client.py cannot currently build,
    for two reasons worth knowing before any of this is implemented.

      1. `computer_use` is a BUILT-IN Gemini tool object, not a function
         declaration. gemini_tool_declarations() translates Anthropic-shaped
         function schemas; there is no path through client.chat() that emits
         `Tool(computer_use=...)`, so this calls the SDK directly.
      2. The loop must return each screenshot INSIDE the function response, as
         `FunctionResponse.parts[].inline_data`. Our client sends tool-result
         images on an adjacent user turn instead (the `response` dict really
         must be JSON, as _tool_result_content_to_text says) — a channel that
         is fine for ordinary tools that return images but is not the one the
         computer-use contract specifies. Variant 4 exists to find out whether
         that channel is accepted before anyone builds on it.

    Why probe at all when the model card lists computer use as supported: the
    same reason check_provenance() exists. This script's doctrine is that a
    capability is not verified until THIS key called THIS model ID and the API
    agreed — docs, sibling models, and the ID a model replaced do not transfer.

    Prints, per variant, whether the API accepted the request and what came
    back. The action NAMES and ARG SHAPES in that output are the real payload:
    Google's reference implementation dispatches two different generations of
    them (click/type/navigate vs click_at/type_text_at/open_web_browser), and
    which one a model speaks decides the dispatch table we would write."""
    from google import genai
    from google.genai import types as gtypes

    # types.ComputerUse postdates our google-genai floor (>=2.9.0), so an
    # older SDK on the box would fail this probe with a bare AttributeError
    # that reads like the API rejecting us. Say what is actually wrong.
    if not hasattr(gtypes, "ComputerUse"):
        try:
            from importlib.metadata import version
            installed = version("google-genai")
        except Exception:
            installed = "unknown"
        print(f"\nCannot probe: this google-genai ({installed}) has no "
              f"types.ComputerUse.\nUpgrade the SDK, then rerun:  "
              f"pip install -U google-genai")
        return 1

    browser_tool = gtypes.Tool(
        computer_use=gtypes.ComputerUse(
            environment=gtypes.Environment.ENVIRONMENT_BROWSER))

    # One request per variant, in risk order: tool accepted at all -> the two
    # options that would gate an unattended delegate -> the screenshot channel.
    variants = [
        ("computer_use(browser)", browser_tool),
        ("+ injection detection", gtypes.Tool(
            computer_use=gtypes.ComputerUse(
                environment=gtypes.Environment.ENVIRONMENT_BROWSER,
                enable_prompt_injection_detection=True))),
        # Proves the action set can be narrowed. drag_and_drop is the safest
        # thing to exclude: the delegate has never needed it.
        ("+ excluded functions", gtypes.Tool(
            computer_use=gtypes.ComputerUse(
                environment=gtypes.Environment.ENVIRONMENT_BROWSER,
                excluded_predefined_functions=["drag_and_drop"]))),
    ]

    _ROUND_TRIP = "screenshot round-trip"
    task = "Go to example.com."
    screenshot = _blank_screenshot_png()
    budget = max(1024, max_tokens)

    def _first_call(resp):
        """(name, args) of the first function call in a response, or None."""
        for cand in (getattr(resp, "candidates", None) or [])[:1]:
            for part in (getattr(getattr(cand, "content", None), "parts", None) or []):
                fc = getattr(part, "function_call", None)
                if fc and getattr(fc, "name", None):
                    return fc.name, dict(getattr(fc, "args", None) or {})
        return None

    def _text(resp):
        out = ""
        for cand in (getattr(resp, "candidates", None) or [])[:1]:
            for part in (getattr(getattr(cand, "content", None), "parts", None) or []):
                if getattr(part, "text", None) and not getattr(part, "thought", False):
                    out += part.text
        return out.strip()

    # A user turn holding the task plus the current frame — the shape every
    # step of a real computer-use loop sends.
    def _opening_turn():
        return [gtypes.Content(role="user", parts=[
            gtypes.Part(text=task),
            gtypes.Part(inline_data=gtypes.Blob(
                mime_type="image/png", data=screenshot)),
        ])]

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    any_fail = False

    for model in models:
        print(f"\n=== {model} ===")
        first_call = None

        for label, tool in variants:
            try:
                resp = client.models.generate_content(
                    model=model, contents=_opening_turn(),
                    config=gtypes.GenerateContentConfig(
                        max_output_tokens=budget, tools=[tool]),
                )
            except Exception as e:
                any_fail = True
                print(f"  ✗ {label:<24} {type(e).__name__}: {str(e)[:110]}")
                continue

            call = _first_call(resp)
            if call:
                name, args = call
                first_call = first_call or (name, args)
                print(f"  ✓ {label:<24} action={name}({args})")
            else:
                # Accepted but no action: still useful (the tool did not 400),
                # just not enough to read the vocabulary off.
                print(f"  ~ {label:<24} accepted, no action "
                      f"(text={_text(resp)[:50]!r})")

        # Variant 4 needs an action to respond to, so it runs only if one came
        # back: return a screenshot through the channel the contract specifies.
        if not first_call:
            print(f"  - {_ROUND_TRIP:<24} skipped (no action to answer)")
            continue

        name, args = first_call
        try:
            resp = client.models.generate_content(
                model=model,
                contents=_opening_turn() + [
                    gtypes.Content(role="model", parts=[gtypes.Part(
                        function_call=gtypes.FunctionCall(name=name, args=args))]),
                    gtypes.Content(role="user", parts=[gtypes.Part(
                        function_response=gtypes.FunctionResponse(
                            name=name,
                            response={"url": "https://example.com"},
                            parts=[gtypes.FunctionResponsePart(
                                inline_data=gtypes.FunctionResponseBlob(
                                    mime_type="image/png", data=screenshot))],
                        ))]),
                ],
                config=gtypes.GenerateContentConfig(
                    max_output_tokens=budget, tools=[browser_tool]),
            )
        except Exception as e:
            any_fail = True
            print(f"  ✗ {_ROUND_TRIP:<24} {type(e).__name__}: {str(e)[:110]}")
            continue

        follow = _first_call(resp)
        detail = (f"next action={follow[0]}({follow[1]})" if follow
                  else f"text={_text(resp)[:50]!r}")
        print(f"  ✓ {_ROUND_TRIP:<24} FunctionResponse.parts accepted; {detail}")

    print("\nThe action names and arg shapes above decide the Playwright "
          "dispatch table;\na rejected variant decides what the delegate "
          "cannot rely on. Nothing is\nstamped as supported until this run "
          "says so.")
    return 1 if any_fail else 0


def list_models() -> int:
    """Print the generateContent-capable model IDs this key can call, so a
    404 on a configured ID (config.GEMINI_MODEL_*) can be fixed by eye."""
    from google import genai
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    print("Models callable with this key (generateContent):")
    shown = 0
    for m in client.models.list():
        actions = (getattr(m, "supported_actions", None)
                   or getattr(m, "supported_generation_methods", None) or [])
        if actions and "generateContent" not in actions:
            continue
        name = (getattr(m, "name", "") or "").removeprefix("models/")
        display = getattr(m, "display_name", "") or ""
        print(f"  {name:<40} {display}")
        shown += 1
    if not shown:
        print("  (none reported — check the key/project)")
    print(f"\nConfigured: GEMINI_MODEL_FLASH={config.GEMINI_MODEL_FLASH}  "
          f"GEMINI_MODEL_PRO={config.GEMINI_MODEL_PRO}")
    return 0


def check_provenance(models) -> int:
    """Gate the whole run on what we can actually claim about these models.

    Every live check below asks "did the API accept this?". None of them asks
    "have we ever confirmed this model's effort ladder?" — and through that gap
    a model bump can ship a thinking_levels table copied from the docs while
    the suite prints "All checks passed". It stays invisible because the
    offline tests assert our own assumptions and the live checks never send a
    level the caps table doesn't already contain, so an unprobed ladder is
    self-consistent right up until the API rejects it.

    So this reads the `verified` stamp in _GEMINI_CAPS and FAILS on anything
    unprobed, before a single request is sent. Returns the failure count."""
    print("\n=== caps provenance (offline) ===")
    n_fail = 0
    for model in models:
        has_entry, verified = caps_provenance(model)
        status = PASS if (has_entry and verified) else FAIL
        if status == FAIL:
            n_fail += 1
        print(f"  {GLYPH[status]} {model:<26} {describe_caps_provenance(model)}")

    # A selectable model with no caps entry is the same bug seen from the other
    # side: nobody chose to disable its effort dial, they forgot the entry.
    for entry in getattr(config, "SELECTABLE_MODELS", []):
        mid = entry.get("id", "")
        if mid.startswith("gemini-") and mid not in models:
            has_entry, _ = caps_provenance(mid)
            if not has_entry:
                n_fail += 1
                print(f"  {GLYPH[FAIL]} {mid:<26} selectable but has NO CAPS ENTRY")

    if n_fail:
        print("\n  To clear this: run `--probe-thinking` against the exact model\n"
              "  ID above, confirm it accepts every level in that model's\n"
              "  thinking_levels mapping, then stamp the entry in\n"
              "  llm/gemini_client._GEMINI_CAPS with \"verified\": \"YYYY-MM-DD\".\n"
              "  Do not stamp from docs, from a sibling model, or from the ID\n"
              "  this one replaced — a model bump resets provenance.")
    return n_fail


def run_for_model(client: GeminiClient, model: str, max_tokens: int):
    """Run all checks for one model. Returns (n_fail, n_warn)."""
    print(f"\n=== {model} ===")
    n_fail = n_warn = 0
    for label, fn in CHECKS:
        try:
            status, detail = fn(client, model, max_tokens)
        except Exception as e:
            status, detail = FAIL, f"exception: {type(e).__name__}: {str(e)[:160]}"
        print(f"  {GLYPH[status]} {label:<20} {detail}")
        if status == FAIL:
            n_fail += 1
        elif status == WARN:
            n_warn += 1
    return n_fail, n_warn


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Gemini integration smoke test")
    parser.add_argument("--model", help="Gemini model id (default: GEMINI_MODEL_FLASH)")
    parser.add_argument("--both", action="store_true",
                        help="Test both GA models (Flash + Pro)")
    parser.add_argument("--max-tokens", type=int, default=256,
                        help="max_tokens per probe request (default 256)")
    parser.add_argument("--list-models", action="store_true",
                        help="List the model IDs this key can actually call "
                             "(use when a configured ID 404s), then exit")
    parser.add_argument("--probe-thinking", action="store_true",
                        help="Probe which thinking-config variants each model "
                             "accepts (drives the effort-dial caps), then exit")
    parser.add_argument("--probe-cache", action="store_true",
                        help="Probe explicit context caching with tools + "
                             "grounding inside the cache (go/no-go for the "
                             "conversation cache module), then exit")
    parser.add_argument("--probe-computer-use", action="store_true",
                        help="Probe whether each model accepts the built-in "
                             "computer_use tool and report the action "
                             "vocabulary it answers with, then exit")
    args = parser.parse_args()

    if not config.GEMINI_API_KEY:
        print("ERROR: GEMINI_API_KEY is not set (check your .env).", file=sys.stderr)
        return 1

    if args.list_models:
        return list_models()
    if args.probe_thinking:
        models = ([args.model] if args.model
                  else [config.GEMINI_MODEL_FLASH, config.GEMINI_MODEL_PRO])
        return probe_thinking(models, args.max_tokens)
    if args.probe_cache:
        models = ([args.model] if args.model
                  else [config.GEMINI_MODEL_FLASH, config.GEMINI_MODEL_PRO])
        return probe_cache(models, args.max_tokens)

    if args.probe_computer_use:
        # Flash only by default: the browser delegate runs on
        # BROWSER_DELEGATION_MODEL, not the Pro tier.
        models = [args.model] if args.model else [config.GEMINI_MODEL_FLASH]
        return probe_computer_use(models, args.max_tokens)

    if args.both:
        models = [config.GEMINI_MODEL_FLASH, config.GEMINI_MODEL_PRO]
    elif args.model:
        models = [args.model]
    else:
        models = [config.GEMINI_MODEL_FLASH]

    client = GeminiClient(
        api_key=config.GEMINI_API_KEY,
        model=config.GEMINI_MODEL,
        max_tokens=config.GEMINI_MAX_TOKENS,
    )

    # Fail fast with a clear message if the SDK isn't installed.
    try:
        client._get_client()
    except ImportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"Live Gemini smoke test — {len(models)} model(s), max_tokens={args.max_tokens}")
    # Runs first and costs nothing: no point spending real tokens proving the
    # API accepts a table we were never entitled to trust.
    prov_fail = check_provenance(models)
    total_fail = total_warn = 0
    for model in models:
        f, w = run_for_model(client, model, args.max_tokens)
        total_fail += f
        total_warn += w

    print("\nLegend: ✓ pass, ✗ FAIL (real break), ~ transient (rerun)")
    if total_fail:
        print(f"\n{total_fail} check(s) FAILED.")
        return 1
    if total_warn:
        # NOT a pass: a transient can hide a real break behind a flaky moment.
        print(f"\nNo real breaks, but {total_warn} transient warning(s) — "
              f"rerun until fully clean before calling this live-verified.")
        return 1
    if prov_fail:
        # The live surface is green but unproven where it matters most. Say
        # exactly that, rather than a flat "all checks passed" that would let
        # an unprobed model bump through.
        print(f"\nEvery live check passed, but {prov_fail} model(s) carry an "
              f"unproven effort ladder (see caps provenance above).\nThis is NOT "
              f"live-verified yet: the live checks only ever send levels the "
              f"caps table already\ncontains, so they cannot detect a level the "
              f"model would reject. Run --probe-thinking\nand stamp the entry.")
        return 1
    print("\nAll checks passed — the Gemini integration is live-verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
