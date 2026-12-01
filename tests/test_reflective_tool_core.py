"""
The reflective pulse's presence pass (phase 3) routes through native tool
search like every other context: a resident core plus the search tool, with
the rest deferred. Until 2026-09-10 it kept all ~50 tools resident, ~17K
tokens of schema re-read on each of its 8-10 rounds.

The core is what the reflective prompt names by task (intentions, growth
threads, active thoughts, health, memory exploration) plus the pulse-only
tools that exist for it. Pin both halves: the core stays resident, and the
tools the prompt never mentions are deferred rather than dropped.

Run: python -m pytest tests/test_reflective_tool_core.py
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Other test modules stub sys.modules["core"]; this one needs the real package.
from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

import config  # noqa: E402
from agency.tools.definitions import (  # noqa: E402
    get_tool_definitions, REFLECTIVE_CORE, ACTION_CORE, TOOL_SEARCH_TOOL,
)


def _reflective():
    return get_tool_definitions(is_pulse=True, pulse_type="reflective")


def _names(tools):
    return {t.get("name") for t in tools if isinstance(t, dict)}


def test_reflective_set_carries_the_search_tool_first():
    tools = _reflective()
    assert tools[0] is TOOL_SEARCH_TOOL
    assert not tools[0].get("defer_loading", False)


def test_core_is_resident_and_everything_else_is_deferred():
    tools = _reflective()
    resident = {t["name"] for t in tools[1:] if not t.get("defer_loading")}
    deferred = {t["name"] for t in tools[1:] if t.get("defer_loading")}
    # Every emitted core tool is resident; nothing outside the core is.
    assert resident <= REFLECTIVE_CORE, resident - REFLECTIVE_CORE
    assert not (deferred & REFLECTIVE_CORE), deferred & REFLECTIVE_CORE
    # And the core is not an empty promise: the prompt's named tools are there.
    for name in ("search_memories", "set_active_thoughts", "health_check",
                 "create_reminder", "dismiss_reminder", "list_reminders",
                 "set_growth_thread", "remove_growth_thread",
                 "promote_growth_thread"):
        assert name in resident, name


def test_deferred_tools_are_still_reachable_not_dropped():
    """Deferral is not removal: the file/watch/blog tools the reflective
    prompt never names stay in the list (searchable), just not resident."""
    names = _names(_reflective())
    for name in ("read_file", "write_file", "list_watches", "list_blog_posts"):
        assert name in names, f"{name} was dropped rather than deferred"


def test_reflective_core_is_a_superset_of_the_action_core_reflexes():
    """The thought-buffer, active-thoughts, memory-search and reminder
    reflexes are shared across pulse types; reflection adds the growth and
    health tools on top rather than trading any of them away."""
    assert ACTION_CORE <= REFLECTIVE_CORE


def test_kill_switch_restores_the_full_resident_set():
    original = config.TOOL_SEARCH_ENABLED
    config.TOOL_SEARCH_ENABLED = False
    try:
        tools = _reflective()
        assert TOOL_SEARCH_TOOL not in tools
        assert not any(t.get("defer_loading") for t in tools)
    finally:
        config.TOOL_SEARCH_ENABLED = original


def test_pulse_only_tools_stay_pulse_only():
    convo = _names(get_tool_definitions(is_pulse=False))
    for name in ("set_growth_thread", "remove_growth_thread", "promote_growth_thread"):
        assert name in _names(_reflective())
        assert name not in convo
