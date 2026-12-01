"""
Pattern Project - Watch Detector
Ask Haiku a factual question via web search and return a short, structured answer,
plus the normalization/comparison rules used to decide whether the answer changed.

Search-only by design: the AI never fetches arbitrary URLs itself (no SSRF surface,
no bot-hostile/ephemeral-page fragility). The search backend re-discovers the best
current source each time, so URL rot doesn't matter.
"""

import re
from dataclasses import dataclass
from typing import Optional

from agency.delegate_runner import run_structured_task
import config


@dataclass
class CheckResult:
    ok: bool
    answer: Optional[str]
    error: Optional[str]


# Describes the required form of the final ANSWER value, per shape.
_SHAPE_SPEC = {
    "number": (
        "a single number — digits with an optional decimal point and minus sign; "
        "no currency symbols, units, thousands separators, or words"
    ),
    "version": "a single version string, e.g. 3.12.1",
    "yes-no": "exactly YES or NO",
    "short-text": "a short phrase, at most about 10 words",
}

# The model researches freely (web search), then reports via the record_answer
# tool — a typed schema, so the value is structurally a boolean / number / short
# string, not a reasoning trace. We read that typed field and store only it; the
# ANSWER: sentinel (see _extract_answer) is a defensive fallback for the rare case
# the model replies in text instead of calling the tool.
_SYSTEM_PROMPT = (
    "You are a factual lookup service. Use web search to determine the CURRENT "
    "answer to the user's question, then report it by calling the record_answer "
    "tool exactly once as your final action. Set determined=false only if the "
    "evidence genuinely cannot settle the question. If for some reason you cannot "
    "call the tool, instead end your reply with a line: ANSWER: <value> (or "
    "ANSWER: UNKNOWN)."
)


def _record_answer_tool(shape: str) -> dict:
    """A typed tool the model calls to report its verdict. The schema forces the
    answer into the shape (boolean for yes/no, number for numeric watches, a short
    string otherwise), so it can't come back as prose."""
    determined = {
        "type": "boolean",
        "description": "true only if current evidence settles the question",
    }
    if shape == "yes-no":
        props = {
            "determined": determined,
            "answer": {"type": "boolean",
                       "description": "true means YES, false means NO (ignored unless determined)"},
        }
    elif shape == "number":
        props = {
            "determined": determined,
            "value": {"type": "number", "description": "the current numeric value"},
        }
    else:  # version / short-text
        props = {
            "determined": determined,
            "value": {"type": "string",
                      "description": "the current value: " + _SHAPE_SPEC.get(shape, _SHAPE_SPEC["short-text"])},
        }
    return {
        "name": "record_answer",
        "description": "Report the final answer once, after researching. Call this as your last action.",
        "input_schema": {
            "type": "object",
            "properties": props,
            "required": list(props.keys()),
        },
    }


def check_watch(watch) -> CheckResult:
    """Run a watch's question through Haiku + web search; return a structured answer.

    A thin caller of the structured delegate runner (agency/delegate_runner.py),
    which owns the mechanics this module used to hand-roll: the required-web-
    search gate (budget exhausted → skip rather than let the model answer from
    stale training knowledge, which would fake changes), budget usage recording,
    and cost-ledger metering (job_type="watch_check", job_ref=watch id).
    Single shot (max_rounds=1) — a watch that fails this check just runs again
    at its next cadence tick.
    """
    spec = _SHAPE_SPEC.get(watch.answer_shape, _SHAPE_SPEC["short-text"])
    watch_id = str(getattr(watch, "id", "") or "") or None

    result = run_structured_task(
        task=f"Question: {watch.question}\n\nThe answer should be {spec}.",
        result_tool=_record_answer_tool(watch.answer_shape),
        system_prompt=_SYSTEM_PROMPT,
        model=config.DELEGATION_MODEL,  # Haiku tier
        temperature=0.0,
        enable_web_search=True,
        max_rounds=1,
        job_type="watch_check",
        job_ref=watch_id,
        label=f"watch [{watch_id or '?'}] check",
        # Checks run on the watch worker's thread, outside any turn.
        background_label=f"Watch W-{watch_id or '?'}",
    )

    # Hard failure (budget gate, API error) with nothing to parse.
    if result.data is None and not result.text:
        return CheckResult(ok=False, answer=None,
                           error=result.error or "model call failed")

    # Primary: the typed record_answer tool call. Fallback: the ANSWER: sentinel,
    # for the rare case the model answered in text instead of calling the tool.
    value = None
    if result.data is not None:
        value = _value_from_tool(watch.answer_shape, result.data)
    if value is None:
        value = _extract_answer(watch.answer_shape, result.text or "")
    if value is None:
        return CheckResult(ok=False, answer=None,
                           error="no definite typed answer (undetermined / unparseable)")
    return CheckResult(ok=True, answer=value, error=None)


def _value_from_tool(shape: str, ti: dict) -> Optional[str]:
    """Read the typed verdict from a record_answer tool call. None when the model
    marked it undetermined or the field is missing/ill-typed."""
    if not ti.get("determined"):
        return None
    if shape == "yes-no":
        a = ti.get("answer")
        if isinstance(a, bool):
            return "yes" if a else "no"
        s = str(a).strip().lower()
        if s in ("true", "yes"):
            return "yes"
        if s in ("false", "no"):
            return "no"
        return None
    val = ti.get("value")
    if val is None:
        return None
    if shape == "number":
        m = re.search(r"-?\d+(?:\.\d+)?", str(val).replace(",", ""))
        return m.group() if m else None
    return str(val).strip()[: config.WATCH_ANSWER_MAX_CHARS] or None


def _extract_answer(shape: str, text: str) -> Optional[str]:
    """Pull the typed value from the model's final 'ANSWER: <value>' sentinel.

    Returns None when there's no sentinel, the value is UNKNOWN, or it doesn't fit
    the shape — so we only ever store a clean typed value, never a reasoning trace.
    The last sentinel wins (the model may narrate 'ANSWER:' mid-thought).
    """
    value = None
    for line in text.splitlines():
        s = line.strip()
        if s.upper().startswith("ANSWER:"):
            value = s.split(":", 1)[1].strip()
    if not value or value.upper() == "UNKNOWN":
        return None

    if shape == "number":
        m = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
        return m.group() if m else None
    if shape == "yes-no":
        low = value.lower()
        if low.startswith("yes"):
            return "yes"
        if low.startswith("no"):
            return "no"
        return None
    # version / short-text: keep the value, bounded as a safety net.
    return value[: config.WATCH_ANSWER_MAX_CHARS]


def normalize_answer(shape: str, value: Optional[str]) -> str:
    """Canonicalize an answer for comparison so cosmetic variation isn't a 'change'."""
    if value is None:
        return ""
    v = value.strip()

    if shape == "number":
        m = re.search(r"-?\d+(?:\.\d+)?", v.replace(",", ""))
        if not m:
            return v.casefold()
        try:
            f = float(m.group())
            return repr(int(f)) if f.is_integer() else repr(f)
        except ValueError:
            return v.casefold()

    if shape == "yes-no":
        low = v.casefold()
        if low.startswith("yes"):
            return "yes"
        if low.startswith("no"):
            return "no"
        return low

    # version / short-text: trim, collapse internal whitespace, case-insensitive.
    return re.sub(r"\s+", " ", v).casefold()


def answers_differ(shape: str, old: Optional[str], new: Optional[str]) -> bool:
    return normalize_answer(shape, old) != normalize_answer(shape, new)
