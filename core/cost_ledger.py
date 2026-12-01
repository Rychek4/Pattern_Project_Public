"""
Pattern Project - Per-Job LLM Cost Ledger

Persistent token/cost accounting for every LLM call, attributed to the job
that spent it. Rows land in the `job_costs` table; USD figures are estimates
derived from config.MODEL_PRICES, while the token counts are ground truth.

Attribution has two layers:

1. **Automatic**: the LLM router records every non-streaming provider call
   under ``task:<task_type>`` (``task:delegation``, ``task:pulse_action``,
   ...), so baseline coverage needs no caller changes.
2. **Job context** (optional override): a caller that wants finer grouping —
   many calls under one logical job, or a shared reference id — wraps its work
   in ``job_context("newspaper:wire_room", job_ref=edition_id)``. Carried in a
   ContextVar (same pattern as core/tool_telemetry.py), so concurrent threads
   and async tasks cannot clobber each other's label.

Recording is fire-and-forget: it must never raise into the calling path.
Failures go to the health ledger instead. Unknown models record their tokens
with a NULL usd_estimate and a one-per-model health warning.

Both router paths are covered: LLMRouter.chat() records per provider attempt,
and LLMRouter.chat_stream() records each attempt's StreamingState when the
stream ends (including early client disconnects, via the generator finally).
"""

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

import config
from core.health_ledger import record_health_event


# Ambient (job_type, job_ref) for the current logical job. None means "no
# override" — the router falls back to its task-type label.
_current_job: ContextVar[Optional[Tuple[str, Optional[str]]]] = ContextVar(
    "cost_ledger_job", default=None
)

# Models already warned about missing prices, to keep the health ledger quiet.
_warned_models = set()
_warned_lock = threading.Lock()


@contextmanager
def job_context(job_type: str, job_ref: Optional[str] = None):
    """Attribute all LLM calls inside this block to one logical job."""
    token = _current_job.set((job_type, job_ref))
    try:
        yield
    finally:
        _current_job.reset(token)


def current_job() -> Optional[Tuple[str, Optional[str]]]:
    """The ambient (job_type, job_ref) override, or None."""
    return _current_job.get()


@dataclass
class CostSummary:
    """Aggregate over job_costs rows. usd_estimate covers only rows whose
    model had a price entry; unpriced_calls counts the rest."""
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    usd_estimate: float = 0.0
    unpriced_calls: int = 0


def estimate_usd(model: str, tokens_in: int, tokens_out: int,
                 cache_read: int, cache_creation: int) -> Optional[float]:
    """USD estimate from config.MODEL_PRICES (per-Mtok rates), or None when
    the model has no entry. Longest-prefix match so dated IDs resolve."""
    prices = getattr(config, "MODEL_PRICES", {}) or {}
    best = None
    for prefix in prices:
        if model.startswith(prefix) and (best is None or len(prefix) > len(best)):
            best = prefix
    if best is None:
        return None
    p = prices[best]
    return (
        tokens_in * p["in"]
        + tokens_out * p["out"]
        + cache_read * p["cache_read"]
        + cache_creation * p["cache_write"]
    ) / 1_000_000


def record_job_cost(
    job_type: str,
    model: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cache_read: int = 0,
    cache_creation: int = 0,
    job_ref: Optional[str] = None,
) -> None:
    """Append one job_costs row. Never raises into the caller."""
    try:
        if not (tokens_in or tokens_out or cache_read or cache_creation):
            return

        usd = estimate_usd(model, tokens_in, tokens_out, cache_read, cache_creation)
        if usd is None:
            with _warned_lock:
                if model not in _warned_models:
                    _warned_models.add(model)
                    record_health_event(
                        "cost_ledger", "warning",
                        f"No price entry for model '{model}' — recording tokens "
                        f"with NULL usd_estimate (add to config.MODEL_PRICES)"
                    )

        from core.database import get_database
        db = get_database()
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO job_costs
                    (job_type, job_ref, model, tokens_in, tokens_out,
                     cache_read, cache_creation, usd_estimate, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_type or "unknown", job_ref, model or "unknown",
                 int(tokens_in), int(tokens_out), int(cache_read),
                 int(cache_creation), usd, datetime.now().isoformat()),
            )
    except Exception as e:
        try:
            record_health_event("cost_ledger", "warning", f"Failed to record job cost: {e}")
        except Exception:
            pass


def record_llm_response(response, fallback_job_type: str) -> None:
    """Record a router LLMResponse under the ambient job context, falling back
    to `fallback_job_type` when no context is set. Never raises."""
    try:
        job = current_job()
        job_type, job_ref = job if job else (fallback_job_type, None)
        record_job_cost(
            job_type=job_type,
            job_ref=job_ref,
            model=getattr(response, "model", None) or "unknown",
            tokens_in=getattr(response, "tokens_in", 0) or 0,
            tokens_out=getattr(response, "tokens_out", 0) or 0,
            cache_read=getattr(response, "cache_read", 0) or 0,
            cache_creation=getattr(response, "cache_creation", 0) or 0,
        )
    except Exception:
        pass


def record_streaming_state(state, fallback_job_type: str) -> None:
    """Record a StreamingState's accrued tokens under the ambient job context,
    falling back to `fallback_job_type`. Called by the router when a stream
    ends; field names differ from LLMResponse, hence the twin helper.
    Never raises."""
    try:
        job = current_job()
        job_type, job_ref = job if job else (fallback_job_type, None)
        record_job_cost(
            job_type=job_type,
            job_ref=job_ref,
            model=getattr(state, "model", None) or "unknown",
            tokens_in=getattr(state, "input_tokens", 0) or 0,
            tokens_out=getattr(state, "output_tokens", 0) or 0,
            cache_read=getattr(state, "cache_read_input_tokens", 0) or 0,
            cache_creation=getattr(state, "cache_creation_input_tokens", 0) or 0,
        )
    except Exception:
        pass


def sum_job_costs(
    job_type: Optional[str] = None,
    job_ref: Optional[str] = None,
    since: Optional[datetime] = None,
) -> CostSummary:
    """Aggregate job_costs rows, optionally filtered. On query failure returns
    an empty summary and ledgers the error rather than raising."""
    try:
        clauses, params = [], []
        if job_type is not None:
            clauses.append("job_type = ?")
            params.append(job_type)
        if job_ref is not None:
            clauses.append("job_ref = ?")
            params.append(job_ref)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since.isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        from core.database import get_database
        db = get_database()
        with db.get_connection() as conn:
            row = conn.execute(
                f"""
                SELECT COUNT(*),
                       COALESCE(SUM(tokens_in), 0),
                       COALESCE(SUM(tokens_out), 0),
                       COALESCE(SUM(cache_read), 0),
                       COALESCE(SUM(cache_creation), 0),
                       COALESCE(SUM(usd_estimate), 0.0),
                       COALESCE(SUM(CASE WHEN usd_estimate IS NULL THEN 1 ELSE 0 END), 0)
                FROM job_costs {where}
                """,
                params,
            ).fetchone()
        return CostSummary(
            calls=row[0], tokens_in=row[1], tokens_out=row[2],
            cache_read=row[3], cache_creation=row[4],
            usd_estimate=row[5], unpriced_calls=row[6],
        )
    except Exception as e:
        try:
            record_health_event("cost_ledger", "warning", f"Failed to sum job costs: {e}")
        except Exception:
            pass
        return CostSummary()
