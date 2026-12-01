"""
Browser delegate tool loop: a text-only turn is not a finished task.

The delegate signals completion EXPLICITLY, by calling report_result — the
system prompt says "You MUST call this when your task is complete." So a round
that calls no tool at all does not mean the task is done; it means the model
talked instead of acting.

That distinction is not academic, because the same system prompt asks for a
numbered plan before the first tool call. A model that follows the plan
instruction literally emits exactly one text-only turn first, and the loop
used to return that plan verbatim as the task's result — reproduced live on
2026-09-03 against the-internet.herokuapp.com/add_remove_elements/, twice,
including a run whose task text explicitly said not to just state a plan.

Headless: the router is faked at its module binding, so no model is called and
no browser starts.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

import config
from llm.router import LLMProvider, LLMResponse
from llm.types import ToolCall


PLAN = ("I will follow this plan:\n1. Navigate to the page.\n"
        "2. Click 'Add Element' 3 times.\n3. Report the count.")


def _text(body):
    return LLMResponse(text=body, success=True, provider=LLMProvider.ANTHROPIC,
                       model="fake", tokens_in=1, tokens_out=1,
                       tool_calls=[], raw_content=[{"type": "text", "text": body}])


def _reports(result):
    call = ToolCall(id="t1", name="report_result", input={"result": result})
    return LLMResponse(text="", success=True, provider=LLMProvider.ANTHROPIC,
                       model="fake", tokens_in=1, tokens_out=1,
                       tool_calls=[call], raw_content=[])


def _TOOL_CALL():
    """A response that calls a tool — advances a round without idling.

    Deliberately an unknown tool: it runs the executor's error path, which
    never touches the engine, so the loop advances without launching a
    real browser.
    """
    call = ToolCall(id="t9", name="no_such_tool", input={})
    return LLMResponse(text="", success=True, provider=LLMProvider.ANTHROPIC,
                       model="fake", tokens_in=1, tokens_out=1,
                       tool_calls=[call], raw_content=[])


class ScriptedRouter:
    """Returns queued responses in order; records every call it received."""

    def __init__(self, *responses):
        self.queue = list(responses)
        self.calls = []

    def chat(self, **kw):
        self.calls.append(kw)
        return self.queue.pop(0) if self.queue else _text("(exhausted)")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BROWSER_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(config, "BROWSER_CREDENTIALS_PATH", tmp_path / "creds.toml")

    def install(*responses):
        router = ScriptedRouter(*responses)
        monkeypatch.setattr("llm.router.get_llm_router", lambda: router)
        return router
    return install


def _run(task="Click 'Add Element' 3 times and report the count."):
    from agency.tools.delegate import run_delegated_task
    return run_delegated_task(task)


def test_a_plan_is_not_a_result(env):
    """The reproduction: plan on round 1, real work after being nudged."""
    router = env(_text(PLAN), _reports("3 added, 1 deleted, 2 remain."))

    out = _run()

    assert len(router.calls) == 2, "the loop stopped at the plan instead of nudging"
    assert "2 remain" in out


def test_the_nudge_names_the_tool_that_ends_the_task(env):
    """A nudge the model cannot act on is just a wasted round."""
    router = env(_text(PLAN), _reports("done"))
    _run()

    followup = router.calls[1]["messages"][-1]
    assert followup["role"] == "user"
    body = str(followup["content"])
    assert "report_result" in body

    # The model's own turn must be carried forward, or the nudge arrives with
    # no context and the provider sees two user turns in a row.
    assert router.calls[1]["messages"][-2]["role"] == "assistant"


def test_a_model_that_will_not_act_still_terminates(env):
    """Nudging is bounded: text forever must not burn every round."""
    router = env(*[_text(f"still thinking {i}") for i in range(12)])

    out = _run()

    assert len(router.calls) < 12, "unbounded nudging"
    assert "[INCOMPLETE" in out
    assert "still thinking" not in out, "unfinished notes must not cross"


def test_report_result_still_ends_the_task_on_round_one(env):
    """The nudge must not delay a delegate that answers immediately."""
    router = env(_reports("Answered without browsing."))

    out = _run()

    assert len(router.calls) == 1
    assert "Answered without browsing." in out


# ---------------------------------------------------------------------------
# An unfinished delegation must not read like a finished one
# ---------------------------------------------------------------------------

def test_hitting_max_rounds_is_labelled_incomplete(env):
    """The 2026-09-06 failure: five delegations hit max rounds, none reported,
    and Nova wrote a confident match report on the stray working text."""
    router = env(*[_TOOL_CALL() for _ in range(30)])
    out = _run()

    assert "[INCOMPLETE" in out
    assert "only a finished report crosses" in out
    assert "could not obtain it" in out


def test_the_delegates_own_words_never_come_back(env):
    """Changed 2026-10-22: an unfinished delegation's notes are first-person
    commentary written while something was going wrong — the likeliest
    moment for a hostile page to be the cause. Only the label and the loop's
    reason cross; the model's text does not."""
    router = env(*([_text("Found a 2-2 scoreline but could not confirm it")]
                   + [_text("still looking") for _ in range(20)]))
    out = _run()

    assert "[INCOMPLETE" in out
    assert "2-2 scoreline" not in out
    assert "could not obtain it" in out


def test_a_reported_result_is_never_labelled_incomplete(env):
    env(_reports("Final score 2-2."))
    out = _run()

    assert "[INCOMPLETE" not in out
    assert "Final score 2-2." in out


# ---------------------------------------------------------------------------
# Context is reconstructed, not accumulated
#
# Every page-carrying result used to stay in the transcript in full, so by
# round 20 each model call re-sent every snapshot the delegation had ever
# seen — ~60k tokens of dead pages, which is where "15 minutes" came from
# (2026-10-22). Only the newest page is true; the rest render condensed.
# ---------------------------------------------------------------------------

def _calls(*specs):
    """A response calling the given tools: specs are (id, name, input)."""
    calls = [ToolCall(id=i, name=n, input=inp) for i, n, inp in specs]
    raw = [{"type": "tool_use", "id": i, "name": n, "input": inp}
           for i, n, inp in specs]
    return LLMResponse(text="", success=True, provider=LLMProvider.ANTHROPIC,
                       model="fake", tokens_in=1, tokens_out=1,
                       tool_calls=calls, raw_content=raw)


@pytest.fixture
def executor(monkeypatch):
    """Script what the executor returns per tool, without a browser.

    ``script(name)`` is called with the tool name and returns the result
    dict (minus tool_use_id). Page-carrying results carry ``condensed``
    exactly as BrowserToolExecutor would supply it.
    """
    from agency.tools import delegate

    def install(script):
        def execute(self, tool_name, tool_input, tool_use_id):
            result = dict(script(tool_name, tool_input))
            result["tool_use_id"] = tool_use_id
            return result
        monkeypatch.setattr(delegate.DelegateToolExecutor, "execute", execute)
    return install


def _page_result(action, page):
    return {"content": f"{action}\n\n{page}",
            "condensed": f"{action}\n\n[page snapshot omitted]"}


def _tool_results(call):
    """The tool_result blocks in the last user turn of a router call."""
    last = call["messages"][-1]
    assert last["role"] == "user"
    return [b for b in last["content"] if b.get("type") == "tool_result"]


def test_only_the_newest_page_is_sent_in_full(env, executor):
    pages = {"navigate": "SNAPSHOT-ONE [ref=e1]", "click": "SNAPSHOT-TWO [ref=e2]"}
    executor(lambda name, _inp: _page_result(f"did {name}", pages[name]))
    router = env(
        _calls(("t1", "navigate", {"url": "https://x"})),
        _calls(("t2", "click", {"ref": "e1"})),
        _reports("done"),
    )

    _run()

    # Third call: both results are in the transcript. The older one must
    # have lost its page and kept its action line; the newer keeps its page.
    messages = router.calls[2]["messages"]
    results = [b for m in messages if m["role"] == "user"
               and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    assert len(results) == 2
    older, newer = results
    assert "SNAPSHOT-ONE" not in older["content"]
    assert "did navigate" in older["content"]
    assert "SNAPSHOT-TWO" in newer["content"]

    # And in the second call, when it WAS the newest, the first page was whole.
    assert "SNAPSHOT-ONE" in _tool_results(router.calls[1])[0]["content"]


def test_results_without_a_page_are_kept_whole(env, executor):
    """read_text IS the reading — the model reports from it rounds later."""
    def script(name, _inp):
        if name == "read_text":
            return {"content": "Page: Doc\n\nTHE WHOLE ARTICLE TEXT"}
        return _page_result(f"did {name}", f"SNAPSHOT-{name}")
    executor(script)
    router = env(
        _calls(("t1", "navigate", {"url": "https://x"})),
        _calls(("t2", "read_text", {})),
        _calls(("t3", "navigate", {"url": "https://y"})),
        _reports("done"),
    )

    _run()

    messages = router.calls[3]["messages"]
    results = [b for m in messages if m["role"] == "user"
               and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    first_nav, text, second_nav = results
    assert "SNAPSHOT-navigate" not in first_nav["content"]
    assert "THE WHOLE ARTICLE TEXT" in text["content"]
    assert "SNAPSHOT-navigate" in second_nav["content"]


def test_error_results_are_kept_whole(env, executor):
    """An error carries no page; the model may need its wording later."""
    def script(name, _inp):
        if name == "click":
            return {"content": "Element e9 is no longer on the page", "is_error": True}
        return _page_result(f"did {name}", f"SNAPSHOT-{name}")
    executor(script)
    router = env(
        _calls(("t1", "click", {"ref": "e9"})),
        _calls(("t2", "navigate", {"url": "https://x"})),
        _reports("done"),
    )

    _run()

    messages = router.calls[2]["messages"]
    results = [b for m in messages if m["role"] == "user"
               and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    assert "no longer on the page" in results[0]["content"]
    assert results[0].get("is_error") is True


# ---------------------------------------------------------------------------
# A round that repeats the previous round has not moved
# ---------------------------------------------------------------------------

def test_an_identical_round_is_noted_then_ended(env, executor):
    """The reproduction: read_page on a page longer than the cut, forever."""
    executor(lambda name, _inp: _page_result("Re-read the page",
                                             "SAME SNAPSHOT [truncated]"))
    router = env(*[_calls(("t", "read_page", {})) for _ in range(20)])

    out = _run()

    # Round 1 fresh, round 2 a repeat (noted), round 3 a repeat (ended).
    assert len(router.calls) == 3, "a stalled delegation burned extra rounds"
    assert "[INCOMPLETE" in out
    assert "stalled" in out

    # The note rode inside the repeated result, and named the way out.
    noted = _tool_results(router.calls[2])[-1]["content"]
    assert "has not changed" in noted
    assert "read_text()" in noted
    assert "report_result()" in noted
    # The first, fresh result carried no note.
    assert "has not changed" not in _tool_results(router.calls[1])[-1]["content"]


def test_a_changing_page_is_not_a_stall(env, executor):
    counter = {"n": 0}

    def script(name, _inp):
        counter["n"] += 1
        return _page_result("Re-read the page", f"SNAPSHOT {counter['n']}")
    executor(script)
    router = env(*[_calls(("t", "read_page", {})) for _ in range(4)],
                 _reports("done"))

    out = _run()

    assert len(router.calls) == 5
    assert "stalled" not in out
    assert "[INCOMPLETE" not in out


def test_a_different_call_with_the_same_result_is_not_a_stall(env, executor):
    """Same page after a click that did not navigate is normal; the model
    tried something new, so it is not stuck."""
    executor(lambda name, inp: _page_result(f"{name} {inp}", "SAME SNAPSHOT"))
    router = env(
        _calls(("t1", "click", {"ref": "e1"})),
        _calls(("t2", "click", {"ref": "e2"})),
        _calls(("t3", "click", {"ref": "e3"})),
        _reports("done"),
    )

    out = _run()

    assert len(router.calls) == 4
    assert "stalled" not in out


def test_the_stall_note_does_not_mask_the_next_repeat(env, executor):
    """The note is added AFTER the signature is taken, so a model that
    repeats again is still caught (the noted result differs textually)."""
    executor(lambda name, _inp: _page_result("Re-read the page", "SAME"))
    router = env(*[_calls(("t", "read_page", {})) for _ in range(6)])

    _run()

    assert len(router.calls) == 3


def test_a_report_after_the_note_still_ends_cleanly(env, executor):
    executor(lambda name, _inp: _page_result("Re-read the page", "SAME"))
    router = env(
        _calls(("t", "read_page", {})),
        _calls(("t", "read_page", {})),
        _reports("The page says X."),
    )

    out = _run()

    assert len(router.calls) == 3
    assert "[INCOMPLETE" not in out
    assert "The page says X." in out


# ---------------------------------------------------------------------------
# Testimony, not relay
#
# The delegate's report is the only thing that crosses from the open web into
# Nova's context. The prompt asks for it in the delegate's own words, in the
# third person; this is the wall behind that request. A report that shares a
# run of twelve words with anything the delegate read is a copy, and a copy
# does not cross.
# ---------------------------------------------------------------------------

from agency.tools.delegate import (  # noqa: E402
    RELAY_RUN_WORDS,
    REPORT_MAX_CHARS,
    verbatim_runs,
)

ARTICLE = (
    "Claude Duet is a research preview of Claude that you message the way "
    "you'd message a person. Tell it what you need, typed or spoken, and it "
    "works in the apps you've connected. Purchases with Link and Shop Pay. "
    "Claude Duet can pay for purchases you approve using Link or Shop Pay. "
    "Each purchase uses a one-time card that works only for that purchase."
)


def test_a_paste_is_a_relay():
    runs = verbatim_runs("Here is what I found: " + ARTICLE, [ARTICLE])
    assert runs, "a verbatim paragraph passed as testimony"


def test_a_retelling_is_not_a_relay():
    retold = ("The page describes Duet as a preview you message like a person, "
              "working inside connected apps. It says purchases go through Link "
              "or Shop Pay, each on a single-use card for that purchase only.")
    assert verbatim_runs(retold, [ARTICLE]) == []


def test_a_shared_heading_is_not_a_relay():
    """Titles, product names and headings are facts, not copies."""
    report = ('The section titled "Purchases with Link and Shop Pay" explains '
              "that a one-time card is used.")
    assert verbatim_runs(report, [ARTICLE]) == []


def test_case_punctuation_and_line_breaks_do_not_hide_a_copy():
    disguised = ARTICLE.upper().replace(". ", ".\n\n").replace(",", " ;")
    assert verbatim_runs(disguised, [ARTICLE])


def test_nothing_read_means_nothing_to_relay():
    assert verbatim_runs(ARTICLE, []) == []


def test_the_run_length_is_the_contract():
    words = ["w%d" % i for i in range(RELAY_RUN_WORDS)]
    exact = " ".join(words)
    short = " ".join(words[:-1])
    assert verbatim_runs(exact, [exact])
    assert verbatim_runs(short, [exact]) == []


def _report_raw(result, call_id="r1"):
    """A report_result call with raw content, so the loop can continue past it."""
    call = ToolCall(id=call_id, name="report_result", input={"result": result})
    return LLMResponse(text="", success=True, provider=LLMProvider.ANTHROPIC,
                       model="fake", tokens_in=1, tokens_out=1,
                       tool_calls=[call],
                       raw_content=[{"type": "tool_use", "id": call_id,
                                     "name": "report_result",
                                     "input": {"result": result}}])


TESTIMONY = ("The page says Duet is a preview you message like a person and "
             "that purchases run through Link or Shop Pay on one-time cards.")


def test_a_copied_report_is_bounced_then_testimony_is_accepted(env, executor):
    executor(lambda name, _inp: {"content": f"Page: Doc\n\n{ARTICLE}"})
    router = env(
        _calls(("t1", "read_text", {})),
        _report_raw("Found it: " + ARTICLE),
        _report_raw(TESTIMONY),
    )

    out = _run()

    assert len(router.calls) == 3
    assert TESTIMONY in out
    assert "one-time card that works only for that purchase" not in out

    # The bounce rode back as an error tool result naming the rule.
    bounce = _tool_results(router.calls[2])[-1]
    assert bounce.get("is_error") is True
    assert "Testify" in bounce["content"]
    assert "third person" in bounce["content"]
    # The transcript still carries the report attempt, so the provider sees a
    # tool_result for every tool_use.
    assert router.calls[2]["messages"][-2]["role"] == "assistant"


def test_a_second_copy_ends_the_delegation_and_nothing_crosses(env, executor):
    executor(lambda name, _inp: {"content": f"Page: Doc\n\n{ARTICLE}"})
    router = env(
        _calls(("t1", "read_text", {})),
        _report_raw("Found it: " + ARTICLE),
        _report_raw("Really, here: " + ARTICLE),
        _report_raw("never reached"),
    )

    out = _run()

    assert len(router.calls) == 3
    assert "[INCOMPLETE" in out
    assert "repeated the page verbatim" in out
    assert "one-time card that works only" not in out


def test_only_the_report_crosses_on_success(env, executor):
    """A model's running commentary is its plan and scratchpad — first
    person, imperative, never written under the testimony rule. On a
    finished delegation only the report comes back, and an echo of the page
    in that commentary neither crosses nor leaves a withheld note behind."""
    executor(lambda name, _inp: {"content": f"Page: Doc\n\n{ARTICLE}"})

    def _text_with_call(body, call_id):
        call = ToolCall(id=call_id, name="read_text", input={})
        return LLMResponse(text=body, success=True, provider=LLMProvider.ANTHROPIC,
                           model="fake", tokens_in=1, tokens_out=1,
                           tool_calls=[call],
                           raw_content=[{"type": "text", "text": body},
                                        {"type": "tool_use", "id": call_id,
                                         "name": "read_text", "input": {}}])
    router = env(
        _calls(("t1", "read_text", {})),
        _text_with_call("Reading it back: " + ARTICLE, "t2"),
        _report_raw(TESTIMONY),
    )

    out = _run()

    assert TESTIMONY in out
    assert "Reading it back" not in out
    assert "one-time card that works only" not in out


def test_a_plan_written_before_acting_does_not_come_back_on_success(env, executor):
    executor(lambda name, _inp: {"content": "Page: Doc\n\nshort page"})
    router = env(_text(PLAN), _calls(("t1", "read_text", {})),
                 _report_raw("The page is short and says little."))

    out = _run()

    assert "The page is short" in out
    assert "I will follow this plan" not in out


def test_an_incomplete_delegations_notes_never_cross(env, executor):
    """The wall is on everything that leaves, not only on report_result."""
    executor(lambda name, _inp: {"content": f"Page: Doc\n\n{ARTICLE}"})
    router = env(
        _calls(("t1", "read_text", {})),
        _text("Here is the page: " + ARTICLE),
        _text("Here is the page again: " + ARTICLE),
        _text("and again: " + ARTICLE),
    )

    out = _run()

    assert "[INCOMPLETE" in out
    assert "Here is the page" not in out
    assert "one-time card that works only" not in out


def test_a_long_report_is_capped_with_a_notice(env, executor):
    executor(lambda name, _inp: {"content": "Page: Doc\n\nshort"})
    long_report = " ".join(f"word{i}" for i in range(3000))
    assert len(long_report) > REPORT_MAX_CHARS
    router = env(_calls(("t1", "read_text", {})), _report_raw(long_report))

    out = _run()

    assert len(out) < len(long_report)
    assert f"[Report truncated at {REPORT_MAX_CHARS} characters" in out


def test_a_report_that_only_shares_a_heading_crosses(env, executor):
    executor(lambda name, _inp: {"content": f"Page: Doc\n\n{ARTICLE}"})
    report = 'Under "Purchases with Link and Shop Pay" the page says cards are single-use.'
    router = env(_calls(("t1", "read_text", {})), _report_raw(report))

    out = _run()

    assert len(router.calls) == 2
    assert report in out


# ---------------------------------------------------------------------------
# The budget is something the delegate can see
#
# Running out of rounds was all-or-nothing and invisible from the inside:
# round 20 looked like round 1, and everything read was then discarded.
# Live shape (2026-11-16): a read errand for a date nobody had announced
# read seven pages and reported none of them. The round is now written on
# the newest turn, worked out from the transcript at render time, and the
# last round says what it is for.
# ---------------------------------------------------------------------------

def _run_with(max_rounds):
    from agency.tools.delegate import run_delegated_task
    return run_delegated_task("Find the release date.", max_rounds=max_rounds)


def _newest_turn(call):
    """Everything the turn the model is about to answer says, as one string."""
    content = call["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(str(block.get("content", "")) for block in content)


def _went_somewhere(executor):
    # A different result every round, so nothing here is a stall.
    executor(lambda name, inp: {"content": f"{name} reached {inp['url']}"})


def _navigate(i):
    return _calls((f"t{i}", "navigate", {"url": f"https://example.test/{i}"}))


def test_the_first_request_tells_the_delegate_its_budget(env):
    router = env(_reports("done"))
    _run_with(5)

    first = router.calls[0]["messages"]
    assert len(first) == 1
    assert "Find the release date." in first[0]["content"], "the task was lost"
    assert "Round 1 of 5" in first[0]["content"]


def test_every_request_says_which_round_it_is(env, executor):
    _went_somewhere(executor)
    router = env(_navigate(1), _navigate(2), _navigate(3), _reports("done"))
    _run_with(6)

    for round_num, call in enumerate(router.calls, start=1):
        assert f"Round {round_num} of 6" in _newest_turn(call)


def test_an_old_round_count_is_never_resent(env, executor):
    """The count is rendered, not stored: a history carrying "Round 1 of 6"
    on its first turn forever would be a stale number on every turn but one."""
    _went_somewhere(executor)
    router = env(_navigate(1), _navigate(2), _navigate(3), _reports("done"))
    _run_with(6)

    everything = str(router.calls[3]["messages"])
    assert everything.count("[Round ") == 1
    assert "[Round 4 of 6" in everything


def test_a_nudge_carries_the_round_too(env):
    router = env(_text(PLAN), _reports("done"))
    _run_with(5)

    assert "Round 2 of 5" in _newest_turn(router.calls[1])


def test_the_last_round_is_told_to_report(env, executor):
    _went_somewhere(executor)
    router = env(_navigate(1), _navigate(2),
                 _reports("No date has been announced; two pages checked."))
    out = _run_with(3)

    assert "your last" not in _newest_turn(router.calls[1])
    last = _newest_turn(router.calls[2])
    assert "your last" in last and "report_result()" in last
    # And a report made on that round is a finished errand, not a late one.
    assert "[INCOMPLETE" not in out
    assert "No date has been announced" in out


def test_ignoring_the_last_round_is_still_incomplete(env, executor):
    """The line is advice. The label is what Nova can rely on."""
    _went_somewhere(executor)
    env(_navigate(1), _navigate(2), _navigate(3))
    out = _run_with(3)

    assert "[INCOMPLETE" in out
    assert "used all 3 rounds" in out

