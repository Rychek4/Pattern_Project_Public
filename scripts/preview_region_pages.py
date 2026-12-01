#!/usr/bin/env python3
"""Preview region pages against this instance's memory store, without a pulse.

Use it before switching the feature on (REGION_PAGE_ENABLED /
REGION_PAGE_INJECTION_ENABLED). It answers the one question about region
pages that does NOT need live conversation turns: given your regions and
your recent material, does a real reflection call write a page worth
reading? Whether the block earns its prompt space once injected is something
only turns in front of it can show. Page quality only needs the model.

Reads the latest persisted cluster snapshot and assembles exactly what the
Phase 2.5 writer would assemble (engine/region_pages._build_region_blocks),
so what you judge here is what production would send.

A page has three parts: the one-line description, a standing part written to
last, and a recent part. An active region gets all three. A quiet region
with no standing part yet is offered for a description and a standing part
alone, a few per pulse; a quiet region that already has one is not sent.

Costs nothing by default. Three levels:

    python scripts/preview_region_pages.py
        What material each region the writer would see has. No prompt, no call.

    python scripts/preview_region_pages.py --prompt
        The exact prompt the writer would send. Still no call.

    python scripts/preview_region_pages.py --live
        One real call on config.REGION_PAGE_MODEL (TaskType.REGION_PAGES,
        same routing as the pulse's writer).
        Prints the pages. WRITES NOTHING — judge first, store later.

    python scripts/preview_region_pages.py --live --write
        As above, and persists to cluster_definitions for the snapshot the
        material came from. Only after the pages have been read.

--region narrows to one named region, which is the cheap way in: one region's
material is a fraction of the prompt, and one good page settles the question
about as well as six do.

The other half of the script answers the OTHER question that does not need
live turns: given a real query and real embeddings, which region does the
reader nominate, and does the floor sit in the right place?

    python scripts/preview_region_pages.py --query "how is the garden doing"
    python scripts/preview_region_pages.py --query "..." --query "..." --floor 0.3

Costs nothing — embeddings are local, no model call is made. It prints every
region's score against each probe whether or not it cleared a floor, which is
the point: a query that ranks the right region first but under the bar does
not mean nomination is broken, it means the floor is wrong. Run it over
queries you expect to hit AND queries you expect to miss; a floor belongs
between the two distributions.

A third mode calibrates carry-forward, and also needs no model:

    python scripts/preview_region_pages.py --drift

A standing part is copied onto each new snapshot only while the region's
centroid stays within REGION_PAGE_CARRY_FLOOR of the centroid it was written
at. --drift follows every current region back through the retained snapshots
and prints how far its centroid has moved over 1, 2, 5, 10... snapshots, and
which lineages moved furthest with their names then and now. The floor
belongs between the regions that stayed themselves and the ones that became
something else.

Two sources compete. The CENTROID is the mean of a region's members and is
always honest about what it currently contains. The DESCRIPTION is what the
region said it was the last time a page was written for it, and is the only
label that cannot go stale while the page is fresh — a region's stored NAME
is inherited across snapshots and can end up describing what it used to be.
They have separate floors and are ranked by margin above their own floor,
because their raw similarities are not on the same scale. --no-desc-probe
runs centroid-only so the two modes can be compared over one query.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from core.database import init_database  # noqa: E402


RULE = "─" * 76


def _load_model_for_writing() -> bool:
    """Load the pinned embedding model, or explain why we are not writing one.

    config.EMBEDDING_MODEL, not the function's default: every similarity
    threshold in this system is meaningful only inside one model's metric
    space, and verify_embedding_model_pin exists to stop vectors from a
    second model entering the store. A preview that WRITES has to respect
    that as much as main.py does.

    Returns False rather than raising: a page without its description vector
    is still a page worth reading, and the caller says so out loud.
    """
    from core.embeddings import (load_embedding_model, unload_embedding_model,
                                 verify_embedding_model_pin)

    if not load_embedding_model(config.EMBEDDING_MODEL):
        return False
    if not verify_embedding_model_pin():
        unload_embedding_model()
        print("\n!! The loaded embedding model does not match the store's pin.\n"
              "   Not writing description vectors — mixing model spaces is\n"
              "   worse than having none.")
        return False
    return True


def _n(count: int, singular: str, plural: str = "") -> str:
    """"3 memories" / "1 memory" — this output is read by a person."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prompt", action="store_true",
                        help="print the assembled prompt (no model call)")
    parser.add_argument("--live", action="store_true",
                        help="make one real reflective call and print the pages")
    parser.add_argument("--write", action="store_true",
                        help="with --live, persist the pages to the snapshot")
    parser.add_argument("--region", metavar="NAME",
                        help="narrow to one region by name (substring match)")
    parser.add_argument("--window", type=int, metavar="DAYS",
                        help=f"override the working-data window "
                             f"(default {config.REGION_PAGE_WINDOW_DAYS})")
    parser.add_argument("--query", metavar="TEXT", action="append",
                        help="nominate against this turn instead of previewing "
                             "the writer; repeatable, costs nothing")
    parser.add_argument("--floor", type=float, metavar="SIM",
                        help=f"try a different nomination floor for --query "
                             f"(default {config.REGION_PAGE_SNAP_FLOOR})")
    parser.add_argument("--top", type=int, default=6, metavar="N",
                        help="regions to show per probe, floor or no floor "
                             "(default 6)")
    parser.add_argument("--no-desc-probe", action="store_true",
                        help="centroid-only nomination, to A/B the "
                             "description probe over the same query")
    parser.add_argument("--drift", action="store_true",
                        help="how far region centroids move across the "
                             "retained snapshots, to set "
                             "REGION_PAGE_CARRY_FLOOR; costs nothing")
    args = parser.parse_args()

    if args.drift and (args.live or args.prompt or args.write or args.query):
        print("--drift reads stored centroids and nothing else; it does not "
              "combine with the other modes.")
        return 2

    if args.write and not args.live:
        print("--write does nothing without --live: there would be no pages "
              "to write.")
        return 2
    if args.query and (args.live or args.prompt or args.write):
        print("--query is the read side and never calls a model; it does not "
              "combine with --prompt/--live/--write.")
        return 2
    if args.floor is not None and not args.query:
        print("--floor only affects --query.")
        return 2

    init_database(config.DATABASE_PATH)

    if args.drift:
        return _run_drift(args)

    if args.window is not None:
        config.REGION_PAGE_WINDOW_DAYS = args.window

    from engine import cluster_store, region_pages

    topology = cluster_store.load_latest_topology()
    if topology is None:
        print("No cluster snapshot persisted yet — run a reflective pulse "
              "(or scripts/run_cluster_analysis.py) first.")
        return 1
    if not topology.cluster_names:
        print(f"Snapshot {topology.snapshot_id} has no named regions. Pages "
              f"are keyed by name, so there is nothing to write for.")
        return 1

    if args.query:
        return _run_queries(topology, args)

    names = dict(topology.cluster_names)
    if args.region and not any(args.region.lower() in n.lower()
                               for n in names.values()):
        print(f"No region name contains {args.region!r}. Available:")
        for name in sorted(names.values()):
            print(f"  {name}")
        return 1

    # Build with the FULL name map, then narrow. Narrowing the map first
    # would make every other region look unnamed to the writer, which is a
    # different condition with its own (misleading) log line.
    blocks = region_pages._build_region_blocks(topology.snapshot_id, names)
    if args.region:
        needle = args.region.lower()
        blocks = [b for b in blocks if needle in (b["name"] or "").lower()]

    scope = f" matching {args.region!r}" if args.region else ""
    print(f"\nsnapshot {topology.snapshot_id}  ({topology.created_at[:16]})")
    print(f"window   last {config.REGION_PAGE_WINDOW_DAYS} days")
    active = [b for b in blocks if not b["standing_only"]]
    print(f"regions  {len(names)} named, {len(active)} with material "
          f"in the window, {len(blocks) - len(active)} quiet and due a "
          f"standing part{scope}\n")

    if not blocks:
        print("Nothing is active in the window and no quiet region lacks a "
              "standing part —\nnothing would be written. Widen the window "
              "with --window to see further back.")
        return 0

    print(RULE)
    for block in blocks:
        print(f"  label {block['label']:>3}  {block['name']}")
        if block["standing_only"]:
            print(f"          quiet — standing part only, from "
                  f"{_n(len(block['sample']), 'sampled memory', 'sampled memories')}")
            continue
        basis = (f"revises the standing part written "
                 f"{(block['previous_standing_written'] or '')[:10]}"
                 if block["previous_standing"] else
                 f"first standing part, from "
                 f"{_n(len(block['sample']), 'sampled memory', 'sampled memories')}")
        print(f"          {_n(len(block['memories']), 'memory', 'memories')}, "
              f"{_n(len(block['narratives']), 'episode')}, "
              f"{_n(len(block['files']), 'file')}; {basis}")
    print(RULE)

    if not (args.prompt or args.live):
        print("\nAdd --prompt to see what would be sent, --live to send it.")
        return 0

    prompt = region_pages._build_prompt(blocks)
    approx_tokens = len(prompt) // 4

    if args.prompt:
        print(f"\n{RULE}\nSYSTEM PROMPT\n{RULE}")
        print(region_pages.SYSTEM_PROMPT)
        print(f"\n{RULE}\nUSER PROMPT  (~{approx_tokens} tokens)\n{RULE}")
        print(prompt)

    if not args.live:
        print(f"\nAdd --live to send this (~{approx_tokens} input tokens to "
              f"{config.REGION_PAGE_MODEL}).")
        return 0

    # Before the call, not after: set_region_pages embeds each description at
    # write time, and get_embedding returns None when no model is loaded. The
    # page would store fine and the vector would not — a complete-looking
    # write with half the point missing.
    model_ready = _load_model_for_writing() if args.write else True
    if args.write and not model_ready:
        print("\n!! Embedding model unavailable — pages will be written "
              "WITHOUT\n   description vectors, and those regions will "
              "nominate on centroid only.")

    print(f"\nCalling {config.REGION_PAGE_MODEL} "
          f"(~{approx_tokens} input tokens, one call)…")

    # Same task type, effort, and thinking flag as the pulse's writer call.
    from llm.router import get_llm_router, TaskType
    router = get_llm_router()
    response = router.chat(
        messages=[{"role": "user", "content": prompt}],
        system_prompt=region_pages.SYSTEM_PROMPT,
        task_type=TaskType.REGION_PAGES,
        temperature=0.7,
        thinking_enabled=True,
    )
    if not response.success:
        print(f"Call failed: {response.error}")
        return 1

    parsed = region_pages._parse_region_blocks(
        response.text, {b["label"] for b in blocks},
        {b["label"] for b in blocks if b["standing_only"]},
    )
    if not parsed:
        print("The response carried no usable region blocks. Raw text:\n")
        print(response.text)
        return 1

    by_label = {b["label"]: b for b in blocks}
    for label, (description, standing, recent) in parsed.items():
        block = by_label.get(label, {})
        print(f"\n{RULE}")
        print(f"{block.get('name', f'label {label}')}")
        print(RULE)
        print(f"\n  DESCRIPTION  {description}\n")
        print("  STANDING")
        print(standing or "  (none returned — a carried one would be kept)")
        if not block.get("standing_only"):
            print("\n  RECENT")
            print(recent or "  (none returned)")

    dropped = {b["label"] for b in blocks} - set(parsed)
    if dropped:
        names_dropped = [by_label[l]["name"] for l in dropped]
        print(f"\n{RULE}")
        print(f"Dropped by the parser (malformed or half-formed): {names_dropped}")

    print(f"\n{RULE}")
    if not args.write:
        print(f"{len(parsed)} page(s) generated. NOTHING WRITTEN.\n"
              f"Re-run with --live --write to persist them to snapshot "
              f"{topology.snapshot_id}.")
        return 0

    written = cluster_store.set_region_pages(topology.snapshot_id, parsed)

    # Read the vectors back rather than trusting the write: "N pages written"
    # is true whether or not any of them can be nominated by description.
    refreshed = cluster_store.load_latest_topology()
    with_vectors = sum(
        1 for label in parsed
        if refreshed and label in refreshed.description_embeddings
    )
    print(f"{written} page(s) written to snapshot {topology.snapshot_id}, "
          f"{with_vectors} with a description vector.")
    if with_vectors < len(parsed):
        print(f"   {len(parsed) - with_vectors} without — those regions "
              f"nominate on centroid only until their next page.")
    if not config.REGION_PAGE_INJECTION_ENABLED:
        print("REGION_PAGE_INJECTION_ENABLED is false — these are stored but "
              "will not reach a prompt until it is flipped.")
    return 0


def _run_queries(topology, args) -> int:
    """Show what the reader would nominate, and where the floor sits.

    Two views per query, because they answer different questions. The first
    is raw geometry — every region's similarity to each probe, floor ignored
    — which is what calibrates REGION_PAGE_SNAP_FLOOR. The second is the
    reader's real decision through RegionPageSource.build_for_query, floor
    and page lookup and all, which is what would actually reach a prompt.
    """
    from core.embeddings import load_embedding_model
    from engine import seam
    from prompt_builder.sources.region_page import RegionPageSource

    # config.EMBEDDING_MODEL, matching main.py. No pin check: this path only
    # reads, and a mismatched model here produces obviously wrong numbers
    # rather than corrupting anything.
    if not load_embedding_model(config.EMBEDDING_MODEL):
        print("Embedding model failed to load — nomination is embedding-based, "
              "so there is nothing to show. Rerun when the model loads.")
        return 1

    floor = args.floor if args.floor is not None else config.REGION_PAGE_SNAP_FLOOR
    use_desc = not args.no_desc_probe
    source = RegionPageSource()

    n_desc = len(topology.description_embeddings)
    if use_desc and n_desc == 0:
        print("\n!! No region has a description vector, so the description "
              "probe cannot\n   fire and --no-desc-probe would print the "
              "same thing. Write a page with\n   --live --write to give one "
              "a vector.")
    print(f"\nsnapshot {topology.snapshot_id}  ({topology.created_at[:16]})")
    print(f"regions  {len(topology.cluster_names)} named, "
          f"{n_desc} with a description vector")
    print(f"floors   centroid {floor}"
          f"{' (overriding config)' if args.floor is not None else ''}, "
          f"description {config.REGION_PAGE_DESC_FLOOR}"
          f"{'  [DISABLED]' if not use_desc else ''}")
    print("         Ranking is similarity as a MULTIPLE of the source's own "
          "floor (x1.00 =\n         at the bar), because the two scales are "
          "not comparable raw.")
    print("         sil = mean silhouette (cohesion), n = member count. "
          "Context, not\n         quality: the broad low-cohesion regions "
          "are the ones worth a page.")

    for query in args.query:
        print(f"\n{RULE}")
        print(f"  {query!r}")
        print(RULE)

        sentences = seam.split_sentences(query)
        probes = (list(sentences) if len(sentences) > 1 else []) + [query]

        for probe in probes:
            tag = "whole turn" if probe == query and len(probes) > 1 else "probe"
            print(f"\n  [{tag}] {probe!r}")
            # The reader's own scorer, unfiltered: a right-region-wrong-floor
            # result is invisible if the floor removes it before you see it.
            scored, _ = source._probe_regions(topology, probe, use_desc)
            ranked = sorted(scored.items(), key=lambda i: -i[1][0])[:args.top]
            if not ranked:
                print("      (no embedding — model unavailable for this probe)")
                continue
            # Size and cohesion ride alongside the similarity, but NOT as a
            # quality signal: in practice they can run the other way. A
            # large region with a silhouette near zero can be the right
            # winner for its query while tighter, higher-silhouette regions
            # are the false positives. The regions that produce good broad
            # pages tend to be the sprawling low-cohesion ones, because
            # sprawl is what puts two related threads inside one region. A
            # cohesion gate would delete exactly the regions this feature
            # exists to serve.
            #
            # They stay printed because they are still the fastest way to see
            # what KIND of region a nomination landed on.
            for label, (strength, sim, src) in ranked:
                mark = "✓" if strength >= 1.0 else " "
                name = topology.cluster_names.get(label) or f"<unnamed {label}>"
                size = topology.cluster_sizes.get(label, 0)
                sil = topology.cluster_silhouettes.get(label)
                sil_s = f"{sil:+.2f}" if sil is not None else "  ?  "
                print(f"      {mark} x{strength:.2f}  {sim:.3f} {src[:4]:<4} "
                      f"sil {sil_s}  n={size:<4} {name}")

        if args.floor is not None:
            saved = config.REGION_PAGE_SNAP_FLOOR
            config.REGION_PAGE_SNAP_FLOOR = args.floor
        try:
            block, trace = source.build_for_query(
                topology, query, use_descriptions=use_desc
            )
        finally:
            if args.floor is not None:
                config.REGION_PAGE_SNAP_FLOOR = saved

        print(f"\n  DECISION")
        if block is None:
            print(f"      no block — {trace['reason']}")
            if trace["votes"]:
                top = trace["votes"][0]
                print(f"      (best was {top['region']!r} at {top['sim']} "
                      f"by {top['source']}, x{top['strength']:.2f})")
        else:
            for sel in trace["selected"]:
                print(f"      inject {sel['region']!r} at {sel['sim']} "
                      f"by {sel['source']} (x{sel['strength']:.2f})")
                kind = ("standing part only" if sel["page_kind"] == "standing"
                        else "standing and recent")
                print(f"      {kind}, written {(sel['written_at'] or '')[:16]}, "
                      f"snapshot {sel['snapshot_id']}")
            print(f"      block is {len(block.content)} chars "
                  f"(~{len(block.content) // 4} tokens) at {block.placement}")

    print(f"\n{RULE}")
    print("Nothing was written and no model was called.")
    return 0


def _run_drift(args) -> int:
    """How far region centroids move across the retained snapshots.

    Each current region is followed back one snapshot at a time by the same
    greedy centroid match naming uses, at the per-step floor. That is the
    lineage a standing part would ride. For each distance back, the
    similarity printed is between the region's centroid NOW and its
    ancestor's THEN: the number carry-forward compares against
    REGION_PAGE_CARRY_FLOOR.
    """
    import numpy as np

    from core.database import get_database
    from core.embeddings import safe_bytes_to_embedding
    from engine.cluster_analysis import _match_centroids

    db = get_database()
    snapshots = db.execute(
        "SELECT id, created_at FROM cluster_snapshots ORDER BY id DESC",
        fetch=True,
    ) or []
    if len(snapshots) < 2:
        print("Fewer than two snapshots are stored — there is no drift to "
              "measure yet.")
        return 1

    def load(snapshot_id):
        centroids, names = {}, {}
        for row in db.execute(
            "SELECT label, centroid, name FROM cluster_definitions "
            "WHERE snapshot_id = ?", (snapshot_id,), fetch=True,
        ) or []:
            vec = safe_bytes_to_embedding(row["centroid"],
                                          config.EMBEDDING_DIMENSIONS)
            if vec is not None:
                centroids[int(row["label"])] = vec
                names[int(row["label"])] = row["name"]
        return centroids, names

    loaded = [load(row["id"]) for row in snapshots]
    now_centroids, now_names = loaded[0]

    # lineage[label] = the label this region had 0, 1, 2... snapshots ago.
    lineage = {label: [label] for label in now_centroids}
    alive = dict(lineage)
    for back in range(1, len(loaded)):
        newer = {chain[-1]: loaded[back - 1][0][chain[-1]]
                 for chain in alive.values()}
        matched, _, _ = _match_centroids(
            loaded[back][0], newer, config.CLUSTER_CENTROID_MATCH_FLOOR
        )
        parent = {pair["new_label"]: pair["old_label"] for pair in matched}
        alive = {label: chain for label, chain in alive.items()
                 if chain[-1] in parent}
        for chain in alive.values():
            chain.append(parent[chain[-1]])
        if not alive:
            break

    floor = config.REGION_PAGE_CARRY_FLOOR
    print(f"\nsnapshots  {len(snapshots)} stored, #{snapshots[-1]['id']} "
          f"({snapshots[-1]['created_at'][:10]}) to #{snapshots[0]['id']} "
          f"({snapshots[0]['created_at'][:10]})")
    print(f"regions    {len(now_centroids)} in the latest snapshot")
    print(f"lineage    followed back at the per-step floor "
          f"{config.CLUSTER_CENTROID_MATCH_FLOOR}")
    print(f"floor      REGION_PAGE_CARRY_FLOOR = {floor}\n")
    print(RULE)
    print("  similarity of a region's centroid now to its ancestor's, "
          "N snapshots back")
    print(RULE)
    print(f"  {'back':>4}  {'lineages':>8}  {'min':>6}  {'p10':>6}  "
          f"{'median':>6}  {'below floor':>11}")

    def sims_at(back):
        out = []
        for label, chain in lineage.items():
            if len(chain) > back:
                then = loaded[back][0][chain[back]]
                out.append((float(np.dot(now_centroids[label], then)), label))
        return out

    deepest = max(len(chain) for chain in lineage.values()) - 1
    steps = [n for n in (1, 2, 3, 5, 10, 15, 20, 30, 39) if n <= deepest]
    if deepest not in steps and deepest > 0:
        steps.append(deepest)
    for back in steps:
        sims = sims_at(back)
        if not sims:
            continue
        values = sorted(v for v, _ in sims)
        below = sum(1 for v in values if v < floor)
        print(f"  {back:>4}  {len(values):>8}  {values[0]:>6.3f}  "
              f"{values[len(values) // 10]:>6.3f}  "
              f"{values[len(values) // 2]:>6.3f}  "
              f"{below:>4} ({100 * below // len(values)}%)")

    print(f"\n{RULE}")
    print("  the lineages that moved furthest — did these become something "
          "else?")
    print(RULE)
    furthest = []
    for label, chain in lineage.items():
        back = len(chain) - 1
        if back == 0:
            continue
        then = loaded[back][0][chain[back]]
        furthest.append((float(np.dot(now_centroids[label], then)), back,
                         loaded[back][1].get(chain[back]), now_names.get(label)))
    for sim, back, then_name, now_name in sorted(furthest, key=lambda f: f[0])[:args.top * 2]:
        mark = "✗" if sim < floor else " "
        print(f"  {mark} {sim:.3f} over {back:>2}  "
              f"{then_name or '<unnamed>'}  →  {now_name or '<unnamed>'}")

    unmatched = sum(1 for chain in lineage.values() if len(chain) == 1)
    print(f"\n{unmatched} region(s) have no ancestor in the previous snapshot "
          f"at the per-step floor.")
    print("Nothing was written and no model was called.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
