"""
Pattern Project - Edition Assembler

Turns a slate into today's built edition: channel selection within the
policy budget, then the edition row. Selection here is the *proposal*; the
editor's compose pass makes the final cut (the editor may drop, never add —
the slate is the whole candidate universe).

Channel order and rules:
1. Page One (quota, ceiling-capped): by convergence, highest first, among
   items with convergence >= 2 — world-significance runs regardless of
   relevance score, but nothing exempts it from the delta bar (already
   applied upstream).
2. Corner (cap): corner-flagged items by composite — the editor's flyers.
3. Sections (rest of budget): remaining items by composite, mapped to the
   policy's section names via source cluster_affinities; wire items and
   unmapped affinities land in default_section. A policy that declares no
   sections files everything under default_section.
"""

from datetime import date, datetime
from typing import Any, Dict, List

from core.logger import log_info, log_error
from core.cost_ledger import sum_job_costs

from agency.newspaper import edition as ed
from agency.newspaper import policy as pol
from agency.newspaper.slate import build_slate


def _source_affinity_map() -> Dict[str, List[str]]:
    """name -> cluster_affinities from the feed-source registry (affinities
    live on the registered source, not on stored items)."""
    try:
        from agency.feeds.sources import list_sources
        return {s.name: s.cluster_affinities
                for s in list_sources(include_inactive=True)}
    except Exception:
        return {}


def map_section(item: Dict[str, Any], source_affinities: Dict[str, List[str]],
                sections: List[Dict[str, Any]], default_section: str) -> str:
    """First policy section whose affinities intersect the union of the
    item's sources' affinities; default_section otherwise (wire sources
    carry no affinities by design, so wire items land there)."""
    item_affinities = set()
    for s in item.get("sources", []):
        item_affinities.update(source_affinities.get(s.get("name"), []))
    if item_affinities:
        for section in sections:
            if item_affinities & set(section.get("affinities", [])):
                return section["name"]
    return default_section


def select_channels(slate: Dict[str, Any], policy) -> Dict[str, Any]:
    """Pick the edition's proposed contents from a slate. Returns
    {page_one: [ids], corner: [ids], sections: {name: [ids]}, total}."""
    items_by_id = {i["id"]: i for i in slate.get("items", [])}
    budget = policy.max_items
    chosen: List[int] = []

    page_one = []
    quota = min(policy.page_one_quota, policy.page_one_ceiling)
    # Corroborated stories earn the front page first.
    for item_id in slate.get("page_one_candidates", []):
        if len(page_one) >= quota or len(chosen) >= budget:
            break
        page_one.append(item_id)
        chosen.append(item_id)
    # But a newspaper always has a front page. Convergence is how a story
    # earns the lead, never a precondition for having one — modern outlets
    # differentiate at the story level rather than running the same wire
    # copy, so most mornings nothing converges at all. Fill the rest of the
    # quota with the strongest stories on hand; the editor re-places freely.
    for item in slate.get("items", []):  # already sorted by composite
        if len(page_one) >= quota or len(chosen) >= budget:
            break
        if item["id"] in chosen:
            continue
        page_one.append(item["id"])
        chosen.append(item["id"])

    corner = []
    corner_pool = [i for i in slate.get("items", [])
                   if i.get("corner_candidate") and i["id"] not in chosen]
    for item in corner_pool:
        if len(corner) >= policy.corner_cap or len(chosen) >= budget:
            break
        corner.append(item["id"])
        chosen.append(item["id"])

    sections: Dict[str, List[int]] = {}
    section_defs = policy.sections
    affinities = _source_affinity_map()
    for item in slate.get("items", []):  # already sorted by composite
        if len(chosen) >= budget:
            break
        if item["id"] in chosen:
            continue
        name = map_section(item, affinities, section_defs, policy.default_section)
        sections.setdefault(name, []).append(item["id"])
        chosen.append(item["id"])

    # Personal inserts: per-owner interest matches NOT in the shared body,
    # capped. Insert items ride outside the shared edition budget — they're
    # the folded flyer, not the paper.
    inserts: Dict[str, List[int]] = {}
    for owner, ids in (slate.get("insert_candidates") or {}).items():
        picks = [i for i in ids if i not in chosen][:policy.insert_cap]
        if picks:
            inserts[owner] = picks

    return {
        "page_one": page_one,
        "corner": corner,
        "sections": sections,
        "inserts": inserts,
        "total": len(chosen),
        "titles": {str(i): items_by_id[i].get("title") for i in chosen
                   if i in items_by_id},
    }


def build_edition(build_date: date = None, include_wire: bool = True,
                  trigger: str = "worker") -> "ed.Edition":
    """Run the full morning build: slate → selection → edition row.

    One edition per calendar day (schema-enforced). Any failure writes a
    'failed' row so the provider delivers the one-line notice instead of
    silence — the paper arrives or says why it didn't."""
    build_date = build_date or date.today()
    existing = ed.get_edition_for_date(build_date)
    if existing is not None:
        return existing

    try:
        slate = build_slate(include_wire=include_wire, trigger=trigger)
        policy = pol.load_policy()
        selection = select_channels(slate, policy)

        costs = sum_job_costs(job_ref=slate["run_ref"])
        colophon = {
            "sources_consulted": (slate.get("source_sync") or {}).get("applied")
                                 or slate["stage_counts"].get("candidates", 0),
            "items_evaluated": slate["stage_counts"].get("candidates", 0),
            "items_dropped_delta": slate["stage_counts"].get("delta_dropped", 0),
            "items_dropped_dedup": slate["stage_counts"].get("dedup_collapsed", 0),
            "items_suppressed": slate["stage_counts"].get("suppressed", 0),
            "items_held_embargo": slate["stage_counts"].get("embargo_held", 0),
            "items_selected": selection["total"],
            "page_one_count": len(selection["page_one"]),
            "corner_count": len(selection["corner"]),
            "wire_room": slate.get("wire_room"),
            "assembly_cost_usd": round(costs.usd_estimate, 4),
            "assembly_tokens_in": costs.tokens_in,
            "assembly_tokens_out": costs.tokens_out,
            "policy_version": slate["policy_version"],
            "auctions_run": 0,
        }
        built = ed.create_edition(build_date, slate["run_ref"], slate,
                                  selection, colophon, slate["policy_version"])
        log_info(
            f"NEWSPAPER: built edition No. {built.edition_number} for "
            f"{build_date.isoformat()} — {selection['total']} selected "
            f"(P1 {len(selection['page_one'])}, corner "
            f"{len(selection['corner'])}), ${colophon['assembly_cost_usd']}",
            prefix="📰",
        )
        return built
    except Exception as e:
        log_error(f"NEWSPAPER: edition build failed: {e}")
        from core.health_ledger import record_health_event
        record_health_event(
            "newspaper", "error",
            f"Edition build for {build_date.isoformat()} failed: {e} — a "
            f"one-line notice will be delivered instead of the paper"
        )
        return ed.create_failed_edition(build_date, str(e))
