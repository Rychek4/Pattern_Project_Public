"""
Tool search emulation (llm/tool_search_emulation.py) — the Gemini path's
client-side stand-in for Anthropic's server-side tool search.

Pins: the ranking over deferred tools; the executor handler returning
matches plus definitions to load; the tool loop declaring loaded tools for
the rest of the set and leaving an Anthropic-shaped set untouched; the
Gemini client sending a pass with loaded tools uncached; and that the
Anthropic request never carries the emulated tool.
"""

from types import SimpleNamespace

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from llm.tool_search_emulation import (  # noqa: E402
    LOADED_BY_SEARCH_KEY, TOOL_SEARCH_TOOL_NAME, describe_no_match, has_loaded_tools,
    loaded_copy, merge_loaded, rank_tools,
)


def _tool(name, desc, deferred=True):
    t = {"name": name, "description": desc, "input_schema": {"type": "object"}}
    if deferred:
        t["defer_loading"] = True
    return t


CATALOG = [
    _tool("search_memories", "Search your long-term memory for facts.", deferred=False),
    _tool("read_file", "Read a file from the sandbox. Dropped files land in recent_downloads."),
    _tool("write_file", "Write text to a file in the sandbox."),
    _tool("create_watch", "Watch a fact on the web for changes over time."),
    _tool("list_watches", "List your watches and their status."),
    _tool("publish_blog_post", "Publish a post to the blog."),
    _tool("manage_desk", "Read and tend the Desk: the human's own work in hand."),
]


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------

def test_rank_prefers_name_hits_and_only_searches_deferred_tools():
    ranked = [t["name"] for _, t in rank_tools(CATALOG, "write a file")]
    assert ranked[0] == "write_file"
    assert "read_file" in ranked
    assert "search_memories" not in ranked           # resident: never a search result


def test_rank_stems_plurals_and_ignores_stopwords():
    ranked = [t["name"] for _, t in rank_tools(CATALOG, "I want to see my watches")]
    assert ranked[:2] == ["list_watches", "create_watch"] or set(ranked[:2]) == {"list_watches", "create_watch"}
    assert rank_tools(CATALOG, "the a to") == []
    assert rank_tools(CATALOG, "") == []


def test_rank_limit_and_no_match_text():
    assert len(rank_tools(CATALOG, "file watch blog desk memory", limit=2)) == 2
    text = describe_no_match("juggling", CATALOG)
    assert text.startswith('No tools matched "juggling"')
    assert "manage_desk" in text and "search_memories" not in text


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def test_loaded_copy_and_merge_replace_the_deferred_entry():
    copy = loaded_copy(CATALOG[1])
    assert "defer_loading" not in copy and copy[LOADED_BY_SEARCH_KEY] is True
    assert "defer_loading" in CATALOG[1]            # original untouched
    merged = merge_loaded(CATALOG, [copy])
    names = [t["name"] for t in merged]
    assert names.count("read_file") == 1
    assert not merged[names.index("read_file")].get("defer_loading")
    assert has_loaded_tools(merged) and not has_loaded_tools(CATALOG)
    assert merge_loaded(CATALOG, []) == CATALOG


# ---------------------------------------------------------------------------
# Executor handler
# ---------------------------------------------------------------------------

def test_executor_handler_returns_matches_and_definitions_to_load():
    from agency.tools.executor import ToolExecutor
    ex = ToolExecutor.__new__(ToolExecutor)
    result = ex._exec_tool_search({"query": "publish something on the blog"}, "t1",
                                  {"available_tools": CATALOG})
    assert not result.is_error
    assert result.content.startswith("Loaded 1 tool for the rest of this exchange")
    assert "## publish_blog_post" in result.content
    assert [t["name"] for t in result.loaded_tools] == ["publish_blog_post"]
    assert all(t.get(LOADED_BY_SEARCH_KEY) for t in result.loaded_tools)

    miss = ex._exec_tool_search({"query": "juggling"}, "t2", {"available_tools": CATALOG})
    assert not miss.is_error and miss.loaded_tools is None
    empty = ex._exec_tool_search({"query": "  "}, "t3", {"available_tools": CATALOG})
    assert empty.is_error


# ---------------------------------------------------------------------------
# The tool loop's hook
# ---------------------------------------------------------------------------

def test_loop_hook_declares_loaded_tools_and_leaves_other_sets_alone():
    from agency.tools.response_helper import _merge_loaded_tools
    tools = list(CATALOG)
    # Anthropic-shaped set: no result carries loaded_tools -> same list object.
    plain = [SimpleNamespace(loaded_tools=None), SimpleNamespace(content="x")]
    assert _merge_loaded_tools(tools, plain) is tools
    assert _merge_loaded_tools(tools, []) is tools
    # A search result -> new list with the tool declared, deferred entry replaced.
    hit = [SimpleNamespace(loaded_tools=[loaded_copy(CATALOG[3])])]
    merged = _merge_loaded_tools(tools, hit)
    assert merged is not tools
    assert [t["name"] for t in merged].count("create_watch") == 1
    assert has_loaded_tools(merged)


# ---------------------------------------------------------------------------
# Provider seams
# ---------------------------------------------------------------------------

def test_anthropic_request_never_carries_the_emulated_tool():
    from agency.tools.definitions import get_tool_definitions
    for kw in ({}, {"is_pulse": True, "pulse_type": "action"},
               {"is_pulse": True, "pulse_type": "reflective"}):
        names = [t.get("name") for t in get_tool_definitions(**kw)]
        assert TOOL_SEARCH_TOOL_NAME not in names
        assert "tool_search_tool_bm25" in names       # the native one, unchanged


def test_gemini_pass_with_loaded_tools_is_sent_uncached(monkeypatch):
    from llm import gemini_client as gc
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "GEMINI_EXPLICIT_CACHE_ENABLED", True, raising=False)
    client = gc.GeminiClient.__new__(gc.GeminiClient)
    client._prefix_cache = None
    loaded = merge_loaded(CATALOG, [loaded_copy(CATALOG[1])])
    assert client._resolve_cache("gemini-3.8-flash", "sys", loaded, False, cache=True) == (None, None, 0)


def test_nudge_pass_declares_record_already_tried_outright():
    from agency.tools.response_helper import _with_declared
    tools = [_tool("search_memories", "x", deferred=False), _tool("record_already_tried", "rubric")]
    out = _with_declared(tools, "record_already_tried")
    assert out is not tools
    declared = next(t for t in out if t["name"] == "record_already_tried")
    assert not declared.get("defer_loading") and declared.get(LOADED_BY_SEARCH_KEY)
    assert tools[1].get("defer_loading")                     # original untouched
    # Already resident, or absent: same list object back.
    resident = [_tool("record_already_tried", "rubric", deferred=False)]
    assert _with_declared(resident, "record_already_tried") is resident
    assert _with_declared(tools, "nope") is tools


def test_live_voice_keeps_the_full_set(monkeypatch):
    """A Live API session declares tools once at connect; the bridge opts out
    of the emulation so nothing it could never call is hidden behind search."""
    from llm import gemini_client as gc
    monkeypatch.setattr(config, "GEMINI_TOOL_SEARCH_EMULATION_ENABLED", True, raising=False)
    full = gc.gemini_tool_declarations(CATALOG, emulate_search=False)
    assert [d["name"] for d in full] == [t["name"] for t in CATALOG]
    emulated = gc.gemini_tool_declarations(CATALOG)
    assert [d["name"] for d in emulated] == ["search_memories", TOOL_SEARCH_TOOL_NAME]


def test_nudge_declares_the_tool_only_where_search_cannot_resolve_in_pass():
    from agency.tools.response_helper import _lacks_native_tool_search
    class P:
        def __init__(self, v): self.value = v
    assert _lacks_native_tool_search(SimpleNamespace(provider=P("gemini")))
    assert _lacks_native_tool_search(SimpleNamespace(provider="gemini"))
    assert not _lacks_native_tool_search(SimpleNamespace(provider=P("anthropic")))
    assert not _lacks_native_tool_search(SimpleNamespace())
