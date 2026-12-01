"""
Reminder chains.

The contracts under test:
- the instruction is stored verbatim and rendered verbatim into every hop
- state is replaced whole, under a cap
- the harness owns hop_count and the one-pending-hop rule (replace, never add)
- every end path (no continue, expiry, dismissed hop) goes through close,
  so the row and its reminder never disagree
- hop turns are tagged 'chain:<id>' (the journal is a query, not a table)
"""

from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs


@pytest.fixture
def chains(fresh_db):
    evict_core_stubs()
    import agency.intentions.chains as chains_mod
    import agency.intentions.manager as manager_mod
    chains_mod._chain_manager = None
    manager_mod._intention_manager = None
    return chains_mod.get_chain_manager()


def _pending_for(chain_id):
    from agency.intentions.manager import get_intention_manager
    return [i for i in get_intention_manager().get_pending_intentions() if i.chain_id == chain_id]


NOW = datetime.now().replace(second=0, microsecond=0)


def at(base=None, **delta):
    """The `when` the model would write for base + delta."""
    return ((base or NOW) + timedelta(**delta)).strftime("%Y-%m-%d %H:%M")


def test_start_creates_row_and_exactly_one_hop(chains):
    chain = chains.start("Watch SC, TX, KS tonight. Telegram me. Stop at 1am.",
                         when=at(minutes=30), expires=at(hours=5), now=NOW)
    assert chain.is_open
    assert chain.hop_count == 1
    assert chain.instruction == "Watch SC, TX, KS tonight. Telegram me. Stop at 1am."
    assert chain.expires_at == NOW + timedelta(hours=5)
    hops = _pending_for(chain.id)
    assert len(hops) == 1
    assert hops[0].trigger_at == NOW + timedelta(minutes=30)
    assert hops[0].content.startswith(f"Chain {chain.id} hop 1:")


def test_start_rejects_expiry_before_first_hop_and_non_time(chains):
    from agency.intentions.chains import ChainError
    with pytest.raises(ChainError):
        chains.start("x", when=at(hours=2), expires=at(hours=1), now=NOW)
    with pytest.raises(ChainError):
        chains.start("x", when="next session", expires=at(hours=1), now=NOW)
    with pytest.raises(ChainError):
        chains.start("", when=at(hours=1), expires=at(hours=2), now=NOW)
    assert chains.get_open() == []


def test_continue_replaces_state_and_schedules_one_successor(chains):
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    first_hop = _pending_for(chain.id)[0]
    msg = chains.continue_chain(chain.id, state="gauge A: 3.4 m at 21:40",
                                next_when=at(NOW + timedelta(minutes=10), minutes=30),
                                now=NOW + timedelta(minutes=10))
    assert "hop 2" in msg
    chain = chains.get(chain.id)
    assert chain.hop_count == 2
    assert chain.state == "gauge A: 3.4 m at 21:40"
    hops = _pending_for(chain.id)
    # The first hop is still pending here only because no pulse completed it;
    # continue_chain's one-pending rule dismisses it in favour of the new one.
    assert len(hops) == 1
    assert hops[0].id != first_hop.id
    assert hops[0].trigger_at == NOW + timedelta(minutes=40)

    # A second continue in the same hop REPLACES; it never adds a sibling.
    chains.continue_chain(chain.id, state="revised", next_when=at(NOW + timedelta(minutes=10), minutes=45),
                          now=NOW + timedelta(minutes=10))
    hops = _pending_for(chain.id)
    assert len(hops) == 1
    assert hops[0].trigger_at == NOW + timedelta(minutes=55)
    assert chains.get(chain.id).state == "revised"


def test_state_is_capped_not_rejected(chains):
    from agency.intentions.chains import STATE_MAX_CHARS
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    msg = chains.continue_chain(chain.id, state="x" * (STATE_MAX_CHARS + 500),
                                next_when=at(NOW + timedelta(minutes=10), minutes=30),
                                now=NOW + timedelta(minutes=10))
    assert "cut to" in msg
    assert len(chains.get(chain.id).state) == STATE_MAX_CHARS


def test_omitting_next_when_closes_through_the_one_door(chains):
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    msg = chains.continue_chain(chain.id, state="done", next_when=None,
                                now=NOW + timedelta(minutes=10))
    assert "closed" in msg
    chain = chains.get(chain.id)
    assert not chain.is_open
    assert chain.outcome.startswith("finished")
    assert _pending_for(chain.id) == []
    # Continuing a closed chain is refused.
    from agency.intentions.chains import ChainError
    with pytest.raises(ChainError):
        chains.continue_chain(chain.id, state="more", next_when=at(hours=1))


def test_expiry_is_enforced_by_the_harness(chains):
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=1), now=NOW)
    # next_when past the expiry: no successor, chain closes.
    msg = chains.continue_chain(chain.id, state="s", next_when=at(NOW + timedelta(minutes=10), hours=2),
                                now=NOW + timedelta(minutes=10))
    assert "closed" in msg
    assert not chains.get(chain.id).is_open
    assert _pending_for(chain.id) == []

    # Fire-time past the expiry: continue refuses to schedule at all.
    chain2 = chains.start("watch", when=at(minutes=10), expires=at(hours=1), now=NOW)
    msg = chains.continue_chain(chain2.id, state="s", next_when=at(NOW + timedelta(hours=2), minutes=5),
                                now=NOW + timedelta(hours=2))
    assert "expiry" in msg
    assert not chains.get(chain2.id).is_open
    assert _pending_for(chain2.id) == []


def test_dismissing_the_pending_hop_closes_the_chain(chains):
    from agency.intentions.manager import get_intention_manager
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    hop = _pending_for(chain.id)[0]
    assert get_intention_manager().dismiss_intention(hop.id)
    chain = chains.get(chain.id)
    assert not chain.is_open
    assert f"I-{hop.id}" in chain.outcome


def test_after_hop_closes_a_chain_that_did_not_continue(chains):
    from agency.intentions.manager import get_intention_manager
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    hop = _pending_for(chain.id)[0]
    # The pulse fires and completes the hop; the model never called continue.
    get_intention_manager().trigger_intention(hop.id)
    get_intention_manager().complete_intention(hop.id, outcome="delivered")
    chains.after_hop([chain.id])
    chain = chains.get(chain.id)
    assert not chain.is_open
    assert "without continuing" in chain.outcome

    # And a chain whose hop DID continue is left alone.
    chain2 = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    chains.continue_chain(chain2.id, state="s", next_when=at(NOW + timedelta(minutes=10), minutes=20),
                          now=NOW + timedelta(minutes=10))
    chains.after_hop([chain2.id])
    assert chains.get(chain2.id).is_open


def test_close_is_idempotent_and_dismisses_pending(chains):
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=6), now=NOW)
    assert chains.close(chain.id, outcome="operator cancelled")
    assert not chains.close(chain.id, outcome="again")
    assert _pending_for(chain.id) == []
    assert chains.get(chain.id).outcome == "operator cancelled"


def test_pulse_prompt_renders_instruction_verbatim_from_the_row(chains):
    from agency.intentions.scheduler import get_reminder_pulse_prompt
    from agency.intentions.manager import get_intention_manager
    instruction = "Keep an eye on the SC race.\nPing me on Telegram, not chat.\nStop at 1am."
    chain = chains.start(instruction, when=at(minutes=10), expires=at(hours=5),
                         state="watch: SC · channel: telegram", now=NOW)
    hop = _pending_for(chain.id)[0]
    hop = get_intention_manager().get_intention(hop.id)
    prompt = get_reminder_pulse_prompt([hop])
    assert f"CHAIN {chain.id} · HOP 1" in prompt
    for line in instruction.splitlines():
        assert line in prompt
    assert "do not restate" in prompt
    assert "watch: SC · channel: telegram" in prompt
    assert "chain_continue" in prompt
    assert "EXPIRES" in prompt
    # The plain-reminder section is absent when the batch is only a hop.
    assert "REMINDER:" not in prompt

    # Expired hop renders the final-hop notice.
    rendered = chains.render_for_pulse(chains.get(chain.id), now=NOW + timedelta(hours=6))
    assert "EXPIRED" in rendered and "final hop" in rendered


def test_pulse_prompt_mixes_hops_and_plain_reminders(chains):
    from agency.intentions.scheduler import get_reminder_pulse_prompt
    from agency.intentions.manager import get_intention_manager
    mgr = get_intention_manager()
    chain = chains.start("watch", when=at(minutes=10), expires=at(hours=5), now=NOW)
    hop = mgr.get_intention(_pending_for(chain.id)[0].id)
    plain_id = mgr.create_intention("ask about the meeting", "time",
                                    trigger_at=NOW + timedelta(minutes=10))
    plain = mgr.get_intention(plain_id)
    prompt = get_reminder_pulse_prompt([hop, plain])
    assert f"CHAIN {chain.id}" in prompt
    assert "ask about the meeting" in prompt
    assert "REMINDER:" in prompt


def test_hop_turns_get_the_chain_tag(chains):
    from agency.intentions.chains import chain_tag, chain_ids_of
    from agency.intentions.manager import get_intention_manager
    mgr = get_intention_manager()
    a = chains.start("a", when=at(minutes=10), expires=at(hours=5), now=NOW)
    b = chains.start("b", when=at(minutes=10), expires=at(hours=5), now=NOW)
    hops = [mgr.get_intention(_pending_for(c.id)[0].id) for c in (a, b)]
    plain = mgr.get_intention(mgr.create_intention("x", "time", trigger_at=NOW))
    assert chain_tag([plain]) is None
    assert chain_tag([hops[0]]) == f"chain:{a.id}"
    assert chain_tag([hops[0], plain, hops[1]]) == f"chain:{a.id},{b.id}"
    assert chain_ids_of([hops[1], hops[1]]) == [b.id]


def test_tools_are_registered_and_continue_is_resident():
    from agency.tools.definitions import (
        get_tool_definitions, CONVERSATION_CORE, ACTION_CORE, REFLECTIVE_CORE,
    )
    names = {t["name"] for t in get_tool_definitions()}
    assert {"chain_start", "chain_continue"} <= names
    # chain_continue is resident wherever a hop can fire. chain_start is
    # rare and deliberate: found by search in chat and action pulses (Nov
    # 2026 residency rule), resident only in the reflective core.
    for core in (CONVERSATION_CORE, ACTION_CORE, REFLECTIVE_CORE):
        assert "chain_continue" in core
    assert "chain_start" in REFLECTIVE_CORE
    assert "chain_start" not in CONVERSATION_CORE
    assert "chain_start" not in ACTION_CORE
    # The executor map is private; the dispatch reads the module source.
    import inspect, agency.tools.executor as ex
    src = inspect.getsource(ex)
    assert '"chain_start": self._exec_chain_start' in src
    assert '"chain_continue": self._exec_chain_continue' in src


def test_executor_round_trip(chains):
    from agency.tools.executor import ToolExecutor
    ex = ToolExecutor()
    r = ex._exec_chain_start(
        {"instruction": "watch the deploy", "when": at(minutes=15), "expires": at(hours=3)},
        "tu1", {})
    assert not r.is_error, r.content
    assert "Chain" in r.content and "I-" in r.content
    chain = chains.get_open()[0]
    r = ex._exec_chain_continue(
        {"chain_id": chain.id, "state": "deploy at 40%", "next_when": at(minutes=15)},
        "tu2", {})
    assert not r.is_error, r.content
    assert "hop 2" in r.content
    r = ex._exec_chain_continue({"chain_id": "nope", "state": ""}, "tu3", {})
    assert r.is_error
    r = ex._exec_chain_continue({"chain_id": chain.id, "state": "done"}, "tu4", {})
    assert not r.is_error and "closed" in r.content
    assert not chains.get(chain.id).is_open


def test_chain_start_echoes_the_exact_first_hop(chains):
    from agency.tools.executor import ToolExecutor
    from core.temporal import format_exact_moment
    first = (datetime.now() + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    r = ToolExecutor()._exec_chain_start(
        {"instruction": "watch", "when": at(first), "expires": at(days=3)},
        "tu1", {})
    assert not r.is_error, r.content
    assert f"Hop 1 fires {format_exact_moment(first)}" in r.content


def test_create_reminder_stores_the_moment_written_and_says_so(chains):
    """The tool path end to end: an absolute `when` is stored as written and
    echoed back; a phrase the old parser would have guessed at is refused."""
    from agency.tools.executor import ToolExecutor
    from agency.intentions.manager import get_intention_manager
    from core.temporal import format_exact_moment
    ex = ToolExecutor()
    at = (datetime.now() + timedelta(days=2)).replace(hour=15, minute=15, second=0, microsecond=0)

    r = ex._exec_create_reminder({"when": at.strftime("%Y-%m-%d %H:%M"), "what": "ping"}, "tu1", {})
    assert not r.is_error, r.content
    assert f"fires {format_exact_moment(at)}" in r.content
    [stored] = get_intention_manager().get_pending_intentions()
    assert stored.trigger_at == at

    r = ex._exec_create_reminder({"when": "tomorrow at 7am", "what": "ping"}, "tu2", {})
    assert r.is_error and "YYYY-MM-DD HH:MM" in r.content
    assert len(get_intention_manager().get_pending_intentions()) == 1
