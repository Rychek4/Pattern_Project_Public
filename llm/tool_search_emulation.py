"""
Pattern Project - Tool search emulation (for providers without the native tool)

The Anthropic path defers most tools behind the API's server-side tool search:
the deferred definitions travel with the request, the model searches, and the
matches expand into context inside the same response. The Gemini API has no
equivalent — every function the model may call must be declared in the
request, and a request carrying ``defer_loading`` is rejected (python-genai
issue 2185, open). So this module gives a provider without the native tool
the same FRAME, client-side:

  1. The request declares the resident core plus one function, ``tool_search``.
  2. The AI calls it with a plain-language query. The executor ranks the
     deferred definitions by name and description (lexical, pure Python —
     the catalog is ~45 entries) and returns the matches.
  3. The tool loop (agency/tools/response_helper.py) appends the matched
     definitions, un-deferred, to the set's tool list, so the next request
     declares them and the model can call them.

What differs from the native feature, by construction: one extra model round
trip per search (the discovered declarations have to be in the NEXT request),
and loaded tools live for the rest of the set only, exactly as searched tools
do on the Anthropic path today (history is rendered as text; nothing about a
search persists across turns).

Caching: a Gemini request that references a cached prefix cannot also carry
its own tools (probe-verified 400), so a pass whose tool list has grown past
the core is sent with the prefix inline and uncached — never a new cache
entry per loaded combination. The base entry (system + core declarations) is
untouched. See llm/gemini_client.py.

Nothing here is reachable on the Anthropic path: the declaration is emitted
by the Gemini translation layer, not by get_tool_definitions, so an Anthropic
request never carries it and the model can never call it.
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

TOOL_SEARCH_TOOL_NAME = "tool_search"

# Marker on a definition the loop appended after a search. The Gemini client
# reads it to decide a request must go uncached; the translation layer drops
# it like every other non-schema key.
LOADED_BY_SEARCH_KEY = "loaded_by_search"

DEFAULT_RESULT_LIMIT = 5

TOOL_SEARCH_TOOL: Dict[str, Any] = {
    "name": TOOL_SEARCH_TOOL_NAME,
    "description": (
        "Find tools that are not loaded yet. Describe what you need in plain "
        "language (what you want to do, or the kind of thing it acts on: files, "
        "reminders, the blog, projects, watches, the desk, email, the browser). "
        "The matching tools load for the rest of this exchange and become "
        "callable on your next turn; the result lists them with their "
        "descriptions. If nothing matches, the result names what is available "
        "so you can search again. Search before assuming you cannot act in an "
        "area you see no tool for."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What you need, in plain language.",
            },
        },
        "required": ["query"],
    },
}

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for", "from",
    "how", "i", "in", "is", "it", "its", "me", "my", "of", "on", "or", "that",
    "the", "this", "to", "use", "want", "with", "you", "your", "need", "tool",
    "tools", "something", "some", "any", "get", "find",
})


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower())
            if len(t) > 2 and t not in _STOPWORDS]


def _stem(token: str) -> str:
    """Crude suffix stripping so 'reminders' meets 'reminder' and 'watching'
    meets 'watch'. Enough for a 45-entry catalog; not a stemmer."""
    for suffix in ("ing", "ers", "ies", "es", "s", "ed"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def is_deferred(tool: Dict[str, Any]) -> bool:
    return bool(tool.get("defer_loading"))


def deferred_tools(tools: Optional[Iterable[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [t for t in (tools or []) if isinstance(t, dict) and is_deferred(t)]


def has_loaded_tools(tools: Optional[Iterable[Dict[str, Any]]]) -> bool:
    return any(isinstance(t, dict) and t.get(LOADED_BY_SEARCH_KEY) for t in (tools or []))


def score_tool(tool: Dict[str, Any], query_tokens: List[str]) -> float:
    """Lexical overlap: a query token in the NAME is worth more than one in
    the description; a token that is a substring of the name counts too
    (the user says "reminder", the tool is create_reminder)."""
    name = (tool.get("name") or "").lower()
    name_tokens = {_stem(t) for t in _tokens(name.replace("_", " "))}
    desc_tokens = {_stem(t) for t in _tokens(tool.get("description") or "")}
    score = 0.0
    for raw in query_tokens:
        tok = _stem(raw)
        if tok in name_tokens:
            score += 3.0
        elif tok and tok in name:
            score += 2.0
        elif tok in desc_tokens:
            score += 1.0
    return score


def rank_tools(tools: Optional[Iterable[Dict[str, Any]]], query: str,
               limit: int = DEFAULT_RESULT_LIMIT) -> List[Tuple[float, Dict[str, Any]]]:
    """Deferred tools matching `query`, best first, scores > 0 only."""
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    scored = [(score_tool(t, query_tokens), t) for t in deferred_tools(tools)]
    scored = [(s, t) for s, t in scored if s > 0]
    scored.sort(key=lambda st: (-st[0], st[1].get("name") or ""))
    return scored[: max(0, int(limit))]


def loaded_copy(tool: Dict[str, Any]) -> Dict[str, Any]:
    """The definition as the next request should declare it: un-deferred,
    marked as loaded by search. The original dict is never mutated."""
    copy = {k: v for k, v in tool.items() if k != "defer_loading"}
    copy[LOADED_BY_SEARCH_KEY] = True
    return copy


def merge_loaded(tools: List[Dict[str, Any]], loaded: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The set's tool list with `loaded` definitions appended, replacing the
    deferred entry of the same name so the list never declares a tool twice.
    Returns a new list; the caller's list is not mutated."""
    by_name = {t.get("name"): t for t in loaded if isinstance(t, dict)}
    if not by_name:
        return list(tools)
    out = [t for t in tools if not (isinstance(t, dict) and t.get("name") in by_name)]
    out.extend(by_name.values())
    return out


def first_sentence(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    cut = text.find(". ")
    head = text if cut < 0 else text[: cut + 1]
    return head if len(head) <= limit else head[: limit - 1].rstrip() + "…"


def describe_matches(matches: List[Tuple[float, Dict[str, Any]]]) -> str:
    """The tool result text: the loaded tools with their full descriptions,
    which is the 'read the description at the moment of use' half of the
    frame. The schema itself rides in the next request's declarations."""
    lines = [f"Loaded {len(matches)} tool{'s' if len(matches) != 1 else ''} for the "
             "rest of this exchange. They are callable from your next turn:"]
    for _, tool in matches:
        lines.append("")
        lines.append(f"## {tool.get('name')}")
        lines.append((tool.get("description") or "").strip())
    return "\n".join(lines)


def describe_no_match(query: str, tools: Optional[Iterable[Dict[str, Any]]]) -> str:
    names = sorted(t.get("name") for t in deferred_tools(tools) if t.get("name"))
    return (f"No tools matched \"{query}\". Tools you can load by name or topic: "
            + ", ".join(names) + ". Search again with different words, or name one.")
