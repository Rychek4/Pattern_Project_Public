"""
Pattern Project - Memory Walk read-time log
The record of what the walk did on each turn (walk_injections).

One row per conversation turn the walk ran on, whatever the outcome. The
walk runs on every turn recall seeded, so unlike the region-page log this
one records refusals too: "below_floor" is the only way a bar set too high
can be told apart from "nothing nearby". The bar is a share of the walk's
water (MEMORY_WALK_MOMENT_MIN_SHARE); the `floor` column holds the share a
row ran under.

Outcomes:
  injected           moments/singles at or above the share went into the prompt
  held               moments/singles cleared the share but injection is off
  below_floor        moments exist, none carries the share
  empty              the walk ran and produced no non-seed candidate
  no_seeds_in_graph  recall returned memories the graph does not hold yet
                     (extracted since the last build) — not a floor problem
  no_graph           no graph could be built or read this turn

Instrumentation only: nothing reads this table into a prompt, and
`scripts/walk_log_report.py` is the intended reader. Every function here is
fail-soft and never raises — a logging failure must not cost a reply.
"""

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from collections import Counter, defaultdict

from core.logger import log_error


OUTCOMES = ("injected", "held", "below_floor", "empty",
            "no_seeds_in_graph", "no_graph")


def record_walk(
    outcome: str,
    prompt: str,
    seed_count: int,
    seeds_in_graph: int,
    candidates: Optional[Any] = None,
    graph_built_at: Optional[str] = None,
    graph_size: Optional[int] = None,
    floor: Optional[float] = None,
    injected_count: int = 0,
    moments_reached: Optional[int] = None,
    seed_moment_share: Optional[float] = None,
) -> bool:
    """Write one turn's decision. Returns True if a row was written.

    Prunes to the newest MEMORY_WALK_LOG_KEEP rows by id; ids are monotonic
    and nothing else deletes from this table, so the prune is a bounded
    delete rather than a scan.
    """
    from config import (MEMORY_WALK_LOG_ENABLED, MEMORY_WALK_LOG_KEEP,
                        MEMORY_WALK_LOG_PROMPT_CHARS)

    if not MEMORY_WALK_LOG_ENABLED:
        return False
    if outcome not in OUTCOMES:
        log_error(f"Memory walk: refusing to log unknown outcome {outcome!r}")
        return False

    try:
        from core.database import get_database

        db = get_database()
        with db.get_connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO walk_injections
                    (created_at, outcome, prompt, seed_count, seeds_in_graph,
                     graph_built_at, graph_size, floor, injected_count,
                     candidates_json, moments_reached, seed_moment_share)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now().isoformat(),
                    outcome,
                    (prompt or "")[:MEMORY_WALK_LOG_PROMPT_CHARS],
                    int(seed_count),
                    int(seeds_in_graph),
                    graph_built_at,
                    None if graph_size is None else int(graph_size),
                    None if floor is None else float(floor),
                    int(injected_count),
                    json.dumps(candidates if candidates is not None else []),
                    None if moments_reached is None else int(moments_reached),
                    None if seed_moment_share is None else float(seed_moment_share),
                ),
            )
            newest = cursor.lastrowid
            if newest and MEMORY_WALK_LOG_KEEP > 0:
                conn.execute(
                    "DELETE FROM walk_injections WHERE id <= ?",
                    (newest - MEMORY_WALK_LOG_KEEP,),
                )
        return True
    except Exception as e:
        log_error(f"Memory walk: read-time log write failed: {e}")
        return False


def get_walk_log(limit: int = 100,
                 outcome: Optional[str] = None) -> List[Dict[str, Any]]:
    """The newest rows, newest first, candidates decoded. Fail-soft to []."""
    try:
        from core.database import get_database

        sql = "SELECT * FROM walk_injections"
        params: List[Any] = []
        if outcome:
            sql += " WHERE outcome = ?"
            params.append(outcome)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = get_database().execute(sql, tuple(params), fetch=True) or []
    except Exception as e:
        log_error(f"Memory walk: read-time log query failed: {e}")
        return []

    out = []
    for row in rows:
        try:
            candidates = json.loads(row["candidates_json"] or "[]")
        except Exception:
            candidates = []
        # A row holds {"moments", "singles", "seed_moments", "params"}. A
        # plain list of house-level candidates also decodes; the summary
        # treats it as singles.
        if isinstance(candidates, list):
            candidates = {"moments": [], "singles": candidates,
                          "seed_moments": [], "params": {}, "legacy": True}
        out.append({
            "id": row["id"],
            "created_at": row["created_at"],
            "outcome": row["outcome"],
            "prompt": row["prompt"],
            "seed_count": row["seed_count"],
            "seeds_in_graph": row["seeds_in_graph"],
            "graph_built_at": row["graph_built_at"],
            "graph_size": row["graph_size"],
            "floor": row["floor"],
            "injected_count": row["injected_count"],
            "moments_reached": row["moments_reached"] if "moments_reached" in row else None,
            "seed_moment_share": row["seed_moment_share"] if "seed_moment_share" in row else None,
            "candidates": candidates,
        })
    return out


def get_walk_stats() -> Dict[str, Any]:
    """Outcome totals and the newest row's time. Fail-soft."""
    out: Dict[str, Any] = {"totals": {}, "last_at": None}
    try:
        from core.database import get_database

        for row in get_database().execute(
            "SELECT outcome, COUNT(*) AS n, MAX(created_at) AS last_at "
            "FROM walk_injections GROUP BY outcome",
            fetch=True,
        ) or []:
            out["totals"][row["outcome"]] = row["n"]
            if not out["last_at"] or (row["last_at"] or "") > out["last_at"]:
                out["last_at"] = row["last_at"]
    except Exception as e:
        log_error(f"Memory walk: read-time log stats failed: {e}")
    return out


def _percentiles(values, points=(10, 25, 50, 75, 90, 99)) -> Dict[int, float]:
    if not values:
        return {}
    arr = sorted(values)
    out = {}
    for p in points:
        k = max(0, min(len(arr) - 1, round((p / 100) * (len(arr) - 1))))
        out[p] = float(arr[k])
    return out


def summarize_log(rows: List[Dict[str, Any]],
                  floor: Optional[float] = None,
                  max_inject: Optional[int] = None) -> Dict[str, Any]:
    """What the floor is read from, over decoded log rows (as get_walk_log
    returns them): pooled-mass distributions for the top moment per turn and
    for every logged moment, how many moments each turn reached outside the
    seeds' batches, how much of the water stayed on the seeds' own streets,
    the dominant-route split over moments, the share each layer delivered
    in aggregate, and the singles' mass. With `floor` (a share of the walk),
    also replays the log under that hypothetical bar: turns that would have
    injected, moments per turn, route split of what would have gone in.

    The one computation behind both scripts/walk_log_report.py and the dev
    page, so the two can never disagree about what the log says. A row
    holding a plain candidate list carries only singles and counts toward
    the singles' figures.
    """
    import config

    max_inject = max_inject or config.MEMORY_WALK_MAX_MOMENTS
    outcomes = Counter(r["outcome"] for r in rows)
    top_moment: List[float] = []
    all_moment: List[float] = []
    top_relative: List[float] = []
    reached: List[int] = []
    seed_share: List[float] = []
    single_mass: List[float] = []
    single_seed_sim: List[float] = []
    moment_seed_sim: List[float] = []
    routes_top: Counter = Counter()
    routes_all: Counter = Counter()
    share_sum: Dict[str, float] = defaultdict(float)
    turns_with_moments = 0
    turns_with_singles = 0
    legacy = 0
    for r in rows:
        c = r.get("candidates") or {}
        if isinstance(c, list):
            c = {"moments": [], "singles": c, "legacy": True}
        if c.get("legacy"):
            legacy += 1
        moments = c.get("moments") or []
        singles = c.get("singles") or []
        if r.get("moments_reached") is not None:
            reached.append(int(r["moments_reached"]))
        if r.get("seed_moment_share") is not None:
            seed_share.append(float(r["seed_moment_share"]))
        if moments:
            turns_with_moments += 1
            top_moment.append(moments[0]["mass"])
            top_relative.append(moments[0].get("relative", 0.0))
            routes_top[moments[0]["dominant"]] += 1
            for m in moments:
                all_moment.append(m["mass"])
                routes_all[m["dominant"]] += 1
                moment_seed_sim.append(m.get("seed_sim", 0.0))
                for layer, share in (m.get("shares") or {}).items():
                    share_sum[layer] += share
        if singles:
            turns_with_singles += 1
            for s_ in singles:
                single_mass.append(s_["mass"])
                single_seed_sim.append(s_.get("seed_sim", 0.0))
    total_share = sum(share_sum.values()) or 1.0

    out: Dict[str, Any] = {
        "rows": len(rows),
        "legacy_rows": legacy,
        "first_at": rows[0]["created_at"] if rows else None,
        "last_at": rows[-1]["created_at"] if rows else None,
        "outcomes": dict(outcomes),
        "turns_with_moments": turns_with_moments,
        "turns_with_singles": turns_with_singles,
        "top_moment_mass": _percentiles(top_moment),
        "all_moment_mass": _percentiles(all_moment),
        "top_moment_relative": _percentiles(top_relative),
        "moments_reached": _percentiles(reached),
        "moments_reached_zero": sum(1 for x in reached if x == 0),
        "seed_moment_share": _percentiles(seed_share),
        "moment_seed_sim": _percentiles(moment_seed_sim),
        "single_mass": _percentiles(single_mass),
        "single_seed_sim": _percentiles(single_seed_sim),
        "routes_top": dict(routes_top),
        "routes_all": dict(routes_all),
        "layer_share": {k: v / total_share for k, v in share_sum.items()},
        "seeds_in_graph_mean": (sum(r.get("seeds_in_graph") or 0 for r in rows)
                                / len(rows)) if rows else 0.0,
        "seed_count_mean": (sum(r.get("seed_count") or 0 for r in rows)
                            / len(rows)) if rows else 0.0,
        "replay": None,
    }

    if floor is not None:
        would_inject = 0
        per_turn: List[int] = []
        routes_in: Counter = Counter()
        for r in rows:
            c = r.get("candidates") or {}
            moments = [] if isinstance(c, list) else (c.get("moments") or [])
            chosen = [m for m in moments if m.get("relative", 0.0) >= floor][:max_inject]
            if chosen:
                would_inject += 1
                per_turn.append(len(chosen))
                for m in chosen:
                    routes_in[m["dominant"]] += 1
        out["replay"] = {
            "floor": float(floor),
            "max_inject": int(max_inject),
            "turns_injecting": would_inject,
            "per_turn_mean": (sum(per_turn) / len(per_turn)) if per_turn else 0.0,
            "per_turn_max": max(per_turn) if per_turn else 0,
            "routes": dict(routes_in),
        }
    return out
