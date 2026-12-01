"""
Pattern Project - Structured Delegate Runner

The generic "hand a bounded job to a cheap model, get typed data back"
primitive. A structured task is a single prompt plus one typed result tool;
the delegate model (Haiku by default) researches — optionally with server-side
web search — and reports by calling the tool, whose input schema forces the
answer into shape. The caller gets the tool's input back as a dict.

This generalizes the watch detector's proven pattern (agency/watches/
detector.py, which is now a thin caller of this module) and is the intended
worker for any bounded summarize/classify/extract job — e.g. Newspaper Mode's
wire room (docs/reference/NEWSPAPER.md, primitive P2).

Contract, mirroring agency/tools/delegate.py's delegate rules:
- Fresh, ephemeral conversation. No memory, no identity, no comms tools,
  no recursion — everything the delegate needs is in the task text.
- Runtime failures (API errors, exhausted budgets, an uncooperative model)
  come back in StructuredTaskResult.error; the runner does not raise for them.
- `enable_web_search=True` means web search is REQUIRED: if the shared daily
  budget is unavailable or exhausted the task fails up front rather than
  letting the model answer from stale training knowledge.
- Every round's token spend is recorded to the cost ledger under the caller's
  job_type/job_ref (this runner bypasses the router, so it meters itself).
- The runner sends no thinking or effort setting, so the model's own
  defaults apply. On Haiku 5.5 that is adaptive thinking at "medium", and
  thinking tokens share `max_tokens` with the answer: a cap sized for the
  answer alone can be spent before the result tool is called.
- Nudge rounds replay the model's turn (thinking blocks included) unchanged
  behind a fixed system prompt and tool list. Keep it append-only: Haiku 5.5
  can reject a replayed thinking block once anything before it has changed.
  A web-search task re-reads its budget each round, which can change the
  tool list, so it should stay single-shot (max_rounds=1) as the watch check
  is.
- Schema enforcement is structural, not validated: the API guarantees the
  tool input matches the schema's types, but the runner does not run a JSON
  Schema validator — callers should treat fields defensively.
"""

import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import config
from core.cost_ledger import record_job_cost
from core.logger import log_info, log_error
from interface.process_panel import ProcessEventType, get_process_event_bus
from llm.anthropic_client import get_anthropic_client
from agency.web_search_limiter import get_web_search_limiter


@dataclass
class StructuredTaskResult:
    """Outcome of one structured task.

    data is the result tool's input dict when the model called it, else None.
    text accumulates the model's free text across rounds, so callers can run
    a defensive fallback parse when the tool was never called.
    """
    ok: bool
    data: Optional[Dict[str, Any]]
    text: str = ""
    error: Optional[str] = None
    web_searches_used: int = 0
    rounds: int = 0


_NUDGE = (
    "You have not reported a result yet. Call the {tool_name} tool now with "
    "your best answer based on the work above."
)


def run_structured_task(
    task: str,
    result_tool: Dict[str, Any],
    system_prompt: str,
    model: Optional[str] = None,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    enable_web_search: bool = False,
    max_rounds: int = 3,
    job_type: str = "structured_task",
    job_ref: Optional[str] = None,
    label: Optional[str] = None,
    background_label: Optional[str] = None,
) -> StructuredTaskResult:
    """Run one bounded task on the delegation model and return typed data.

    Args:
        task: The user-message task text. Must be self-contained — the
            delegate has no other context.
        result_tool: One Anthropic tool definition; its input IS the result.
        system_prompt: Delegate framing (role, rules, when to give up).
        model: Model ID; defaults to config.DELEGATION_MODEL (Haiku tier).
        max_tokens: Per-round output budget, thinking included. The default
            leaves room for both on Haiku 5.5; the 768 / 1024 the callers
            passed on Haiku 4.5 covered the answer alone, and the same text
            is also about 30% more tokens on the newer tokenizer. Callers
            should not shrink it to save money — it is a ceiling against a
            runaway reply, not a spend target.
        temperature: Sampling temperature. The client drops it on models
            that reject sampling params (Haiku 5.5 and every 4.7+ model), so
            it only acts when DELEGATION_MODEL is pinned to an older model.
        enable_web_search: Require server-side web search (fails the task when
            the shared daily budget can't cover it).
        max_rounds: Total model calls. Rounds after the first are nudges used
            only when the model produced text without calling the result tool.
            1 = single shot, no nudging.
        job_type / job_ref: Cost-ledger attribution for every round.
        label: Short display label for the process panel (defaults to a task
            snippet).
        background_label: Set by callers that run outside any turn (a worker
            thread). The task's panel steps then get a group of their own,
            headed by this label, instead of joining whichever turn is newest
            or in flight. Leave unset when a turn's own tool is the caller.

    Returns:
        StructuredTaskResult. `ok` is True iff the result tool was called
        with a dict input.
    """
    model = model or config.DELEGATION_MODEL
    tool_name = result_tool.get("name", "result")
    detail = label or task[:100]

    limiter = None
    if enable_web_search:
        limiter = get_web_search_limiter()
        if not limiter.is_available():
            return StructuredTaskResult(ok=False, data=None,
                                        error="web search unavailable")
        if limiter.get_max_for_request() <= 0:
            return StructuredTaskResult(ok=False, data=None,
                                        error="web search daily budget exhausted")

    event_bus = get_process_event_bus()
    # A background job names its own panel group; both of its events carry
    # the same id so they land together.
    group = {}
    if background_label:
        group = {"group_id": f"bg_{uuid.uuid4().hex[:12]}",
                 "group_label": background_label}
    event_bus.emit_event(ProcessEventType.DELEGATION_START,
                         detail=f"{detail} (structured, max {max_rounds} rounds)",
                         **group)
    start_time = time.time()

    client = get_anthropic_client()
    messages: List[Dict[str, Any]] = [{"role": "user", "content": task}]
    accumulated_text = ""
    searches_used = 0
    last_stop_reason = None

    def _done(result: StructuredTaskResult) -> StructuredTaskResult:
        duration_ms = (time.time() - start_time) * 1000
        status = "ok" if result.ok else f"failed: {result.error or 'no result'}"
        outcome = f"{result.rounds} round(s), {duration_ms:.0f}ms"
        if not result.ok:
            outcome += f" — {status}"
        log_info(
            f"Structured task [{job_type}] {status} — "
            f"{result.rounds} round(s), {duration_ms:.0f}ms",
            prefix="🤖",
        )
        event_bus.emit_event(
            ProcessEventType.DELEGATION_COMPLETE,
            detail=outcome,
            **group,
        )
        return result

    for round_num in range(1, max_rounds + 1):
        web_max = limiter.get_max_for_request() if limiter else None
        if enable_web_search and (web_max is None or web_max <= 0):
            return _done(StructuredTaskResult(
                ok=False, data=None, text=accumulated_text,
                error="web search daily budget exhausted",
                web_searches_used=searches_used, rounds=round_num - 1))

        try:
            resp = client.chat(
                messages=messages,
                system_prompt=system_prompt,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                enable_web_search=enable_web_search,
                web_search_max_uses=web_max,
                tools=[result_tool],
            )
        except Exception as e:
            log_error(f"Structured task [{job_type}] round {round_num} raised: {e}")
            return _done(StructuredTaskResult(
                ok=False, data=None, text=accumulated_text,
                error=str(e)[:300],
                web_searches_used=searches_used, rounds=round_num))

        # Meter this round: the runner calls the client directly (router
        # bypass), so the router's automatic cost recording doesn't see it.
        record_job_cost(
            job_type=job_type,
            job_ref=job_ref,
            model=model,
            tokens_in=getattr(resp, "input_tokens", 0) or 0,
            tokens_out=getattr(resp, "output_tokens", 0) or 0,
            cache_read=getattr(resp, "cache_read_input_tokens", 0) or 0,
            cache_creation=getattr(resp, "cache_creation_input_tokens", 0) or 0,
        )

        used = getattr(resp, "web_searches_used", 0) or 0
        if used and limiter:
            limiter.record_usage(used)
        searches_used += used

        if not resp.success:
            return _done(StructuredTaskResult(
                ok=False, data=None, text=accumulated_text,
                error=resp.error or "model call failed",
                web_searches_used=searches_used, rounds=round_num))

        last_stop_reason = getattr(resp, "stop_reason", None)

        if resp.text:
            accumulated_text = (
                f"{accumulated_text}\n\n{resp.text}".strip()
                if accumulated_text else resp.text
            )

        for tc in (getattr(resp, "tool_calls", None) or []):
            if tc.name == tool_name and isinstance(tc.input, dict):
                return _done(StructuredTaskResult(
                    ok=True, data=tc.input, text=accumulated_text,
                    web_searches_used=searches_used, rounds=round_num))

        if round_num < max_rounds:
            # No result yet: carry the model's turn forward and nudge.
            messages.append({"role": "assistant",
                             "content": resp.raw_content or resp.text or "…"})
            messages.append({"role": "user",
                             "content": _NUDGE.format(tool_name=tool_name)})

    # Say why the last round ended: "max_tokens" (thinking or the answer hit
    # the cap) and "refusal" (a safety classifier declined) both look like a
    # model that simply would not call the tool unless the reason is named.
    why = f" (last stop_reason: {last_stop_reason})" if last_stop_reason else ""
    return _done(StructuredTaskResult(
        ok=False, data=None, text=accumulated_text,
        error=f"{tool_name} tool not called within {max_rounds} round(s){why}",
        web_searches_used=searches_used, rounds=max_rounds))
