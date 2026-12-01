#!/usr/bin/env python3
"""Read the memory-walk log and print what the share bar is doing.

MEMORY_WALK_ENABLED builds the graph and writes one row per turn to
`walk_injections`; MEMORY_WALK_INJECTION_ENABLED delivers. Eligibility is a
share of the walk's water (MEMORY_WALK_MOMENT_MIN_SHARE, the same bar that
defines "reached"), so what this script reads off the log is whether that
bar admits the top moments on normal turns and refuses the island case. No
model, no embeddings, no writes — it only queries the table.

    python scripts/walk_log_report.py
        Outcome counts, the converged-mass distribution of the top candidate
        per turn and of every logged candidate, the dominant-route split, and
        the share each layer delivered in aggregate.

    python scripts/walk_log_report.py --recent 20
        Also the newest N rows: prompt, outcome, and each candidate's id,
        mass, route and seed similarity.

    python scripts/walk_log_report.py --since YYYY-MM-DD
        Restrict everything to rows created on or after that date.

    python scripts/walk_log_report.py --floor 0.005
        What the log would have done under a hypothetical bar, as a SHARE of
        the walk's water (MEMORY_WALK_MOMENT_MIN_SHARE): how many turns would
        have injected, how many moments per turn, and the route split of
        what would have gone in.

Reading the output: a floor belongs between the mass of candidates that
turned out to be worth reading and the mass of ones that did not, and this
script cannot tell those apart — it shows the distribution so the operator
can decide where to cut it. The route split says whether the same-moment and
came-next layers are earning their lambdas or whether resemblance is doing
all the work; the seed-similarity column says how often a candidate is a
near-duplicate of a seed (the case the log is watching for before any guard
is added). `no_seeds_in_graph` counts are not a floor problem: they are
turns whose recall was all memories extracted since the last build.
"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _fmt_pct(dist):
    return "  ".join(f"p{p}={v:.5f}" for p, v in dist.items()) if dist else "(none)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=None,
                        help="SQLite path (default: config.DATABASE_PATH)")
    parser.add_argument("--since", default=None,
                        help="Only rows created on/after this ISO date")
    parser.add_argument("--recent", type=int, default=0,
                        help="Print the newest N rows in full")
    parser.add_argument("--floor", type=float, default=None,
                        help="Replay the log under a hypothetical bar (share of the walk, e.g. 0.005)")
    parser.add_argument("--max-inject", type=int, default=None,
                        help="Cap per turn for the replay (default: config)")
    args = parser.parse_args()

    import config
    db_path = args.db or config.DATABASE_PATH
    max_inject = args.max_inject or config.MEMORY_WALK_MAX_MOMENTS

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM walk_injections"
    params = []
    if args.since:
        sql += " WHERE created_at >= ?"
        params.append(args.since)
    sql += " ORDER BY id"
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as e:
        print(f"Cannot read walk_injections: {e}")
        return 1

    if not rows:
        print("No walk rows logged yet. Is MEMORY_WALK_ENABLED on, and has a turn run?")
        return 0

    from engine.walk_log import summarize_log
    decoded = []
    for r in rows:
        try:
            cands = json.loads(r["candidates_json"] or "[]")
        except Exception:
            cands = []
        decoded.append(dict(r, candidates=cands))
    summary = summarize_log(decoded, floor=args.floor, max_inject=max_inject)

    print(f"Rows: {summary['rows']}   first: {summary['first_at'][:19]}   "
          f"last: {summary['last_at'][:19]}"
          + (f"   (legacy house-level rows: {summary['legacy_rows']})" if summary['legacy_rows'] else ""))
    print("Outcomes:")
    for outcome, n in sorted(summary["outcomes"].items(), key=lambda kv: -kv[1]):
        print(f"  {outcome:<18} {n:>6}  ({100 * n / summary['rows']:.1f}%)")
    print(f"Seeds in graph / recalled, mean: {summary['seeds_in_graph_mean']:.1f} / "
          f"{summary['seed_count_mean']:.1f}")

    print(f"\nTurns with moments: {summary['turns_with_moments']}   "
          f"with singles: {summary['turns_with_singles']}")
    print(f"Moments reached (outside seed batches): {_fmt_pct(summary['moments_reached'])}"
          f"   zero on {summary['moments_reached_zero']} turns")
    print(f"Water that stayed on the seeds' streets: {_fmt_pct(summary['seed_moment_share'])}")
    print(f"Top-moment mass:       {_fmt_pct(summary['top_moment_mass'])}")
    print(f"Top-moment relative:   {_fmt_pct(summary['top_moment_relative'])}")
    print(f"All-moment mass:       {_fmt_pct(summary['all_moment_mass'])}")
    print(f"Moment seed sim (max): {_fmt_pct(summary['moment_seed_sim'])}")
    print(f"Single mass:           {_fmt_pct(summary['single_mass'])}")
    print(f"Single seed sim:       {_fmt_pct(summary['single_seed_sim'])}")
    tw = max(1, summary["turns_with_moments"])
    print("Dominant route, top moment per turn: " + "  ".join(
        f"{k}={v} ({100 * v / tw:.0f}%)"
        for k, v in sorted(summary["routes_top"].items(), key=lambda kv: -kv[1])))
    print("Dominant route, all moments:         " + "  ".join(
        f"{k}={v}" for k, v in sorted(summary["routes_all"].items(), key=lambda kv: -kv[1])))
    print("Mass delivered to moments by layer:  " + "  ".join(
        f"{k}={100 * v:.1f}%" for k, v in sorted(summary["layer_share"].items())))

    replay = summary["replay"]
    if replay:
        print(f"\nReplay at floor {replay['floor']} (cap {replay['max_inject']} moments):")
        print(f"  turns that would inject: {replay['turns_injecting']} / {summary['rows']} "
              f"({100 * replay['turns_injecting'] / summary['rows']:.1f}%)")
        if replay["turns_injecting"]:
            print(f"  moments per injecting turn: mean {replay['per_turn_mean']:.2f}, "
                  f"max {replay['per_turn_max']}")
            print("  route split of injected: " + "  ".join(
                f"{k}={v}" for k, v in sorted(replay["routes"].items(), key=lambda kv: -kv[1])))

    if args.recent:
        print(f"\nNewest {args.recent} rows:")
        for r in rows[-args.recent:][::-1]:
            prompt = (r["prompt"] or "").replace("\n", " ")
            print(f"\n#{r['id']} {r['created_at'][:19]} {r['outcome']}  "
                  f"seeds {r['seeds_in_graph']}/{r['seed_count']}  "
                  f"floor={r['floor']}  injected={r['injected_count']}")
            print(f"  prompt: {prompt[:160]}")
            c = json.loads(r["candidates_json"] or "[]")
            if isinstance(c, list):
                c = {"moments": [], "singles": c}
            share = r["seed_moment_share"]
            share_text = "?" if share is None else f"{share:.2f}"
            print(f"  moments reached {r['moments_reached']}  seed-street share {share_text}")
            for mo in c.get("moments", []):
                flags = "".join(f" {k}" for k in ("eligible", "injected") if mo.get(k))
                print(f"    [{mo.get('date') or '?'} — {(mo.get('sentence') or '(no sentence)')[:90]}]"
                      f"  mass {mo['mass']:.5f} ({100 * mo.get('relative', 0):.0f}%) [{mo['dominant']}]"
                      f" seed_sim {mo.get('seed_sim', 0):.3f}{flags}")
                for m in mo.get("members", []):
                    print(f"        #{m['id']:<6} {m['mass']:.5f} [{m['dominant']}]")
            for x in c.get("singles", []):
                flags = "".join(f" {k}" for k in ("eligible", "injected") if x.get(k))
                print(f"    single #{x['id']:<6} mass {x['mass']:.5f} [{x['dominant']}] "
                      f"seed_sim {x.get('seed_sim', 0):.3f}{flags}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
