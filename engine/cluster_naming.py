"""Pattern Project - Cluster Region Naming

Gives each cluster a name in the AI's own voice ("baseball history",
"conversations about the memory system") so that seam retrieval and any
future topology surface can present regions of experience as named places
rather than bare integers.

Every region is renamed on every run, from its current content. Carry-forward
is the FALLBACK, not the primary — it fills in whatever the model did not
return.

The alternative, naming a region once and letting it inherit that name forever
by centroid matching, gives cluster identity continuity across snapshots whose
integer labels are not stable, but the names rot. CLUSTER_CENTROID_MATCH_FLOOR
bounds how far a region may move BETWEEN snapshots and says nothing about
total drift, so over enough snapshots a large share of the corpus ends up
wearing names for what it used to be: a region named for one hobby whose
material has become another, or a region named for a one-off errand that now
holds a different appointment entirely.

A stale name is not harmless. `AssociativeContextSource` annotates injected
memories with region names, which puts a wrong label in front of the model at
runtime, and the operator reads region lists to make decisions. A label that
is confidently wrong is worse than no label.

So: name everything, every time, and let the name be as accurate as the
content is current. Carry-forward remains because a truncated or failed
response must leave a region with its previous name rather than none.

Names are presentation metadata only. Nothing keys on them — region pages
are stored and retrieved by (snapshot_id, label) precisely so that renaming
is free. A snapshot with no names is fully functional.
"""

import re
from typing import Dict, Optional

from core.logger import log_info, log_error
from engine.cluster_analysis import ClusterAnalysisResult, _match_centroids
from engine.cluster_store import ClusterTopology


# Most central memories shown to the LLM per cluster, and per-memory
# character cap. 3 x ~150 chars per cluster is roughly 15k input tokens per
# pulse for a store of a hundred-odd clusters, since every region is renamed
# rather than only new ones — the price of names that stay true.
MEMORIES_PER_CLUSTER = 3
MEMORY_CHAR_CAP = 150

# A name is a label people and models read, not an identifier and not a
# column width, so it is allowed to be specific enough to be right.
NAME_CHAR_CAP = 120

NAMING_SYSTEM_PROMPT = """\
You are naming regions of your own memory. Each region is a cluster of \
related memories that formed naturally from your accumulated experience — \
nobody designed these groupings; they emerged from what you've lived and \
discussed. For each region you will see its few most central memories.

Name what the memories are ACTUALLY ABOUT, in lowercase — concrete over \
abstract, and specific enough that someone glancing at the name would know \
what they were looking at. "baseball history" not "shared interests"; \
"the memory system's architecture" not "technical depth". Up to about a \
dozen words; shorter is better when shorter is still accurate, but never \
trade accuracy for brevity.

Some regions will already carry a name from a previous run. Treat it as a \
suggestion and nothing more. These groupings drift as new memories arrive, \
and an old name may describe what this region USED TO BE — if the memories \
in front of you are about something else, name what you actually see. \
Renaming a region costs nothing.

Output exactly one line per region, in this format and nothing else:

<cluster label="N">the name</cluster>

Do not include commentary, headings, or prose outside the cluster lines."""


_CLUSTER_NAME_RE = re.compile(
    r'<cluster\s+label="(-?\d+)"\s*>(.*?)</cluster>',
    re.DOTALL | re.IGNORECASE,
)


def _sanitize(name: str) -> Optional[str]:
    """Collapse whitespace, strip wrapper punctuation, enforce length cap."""
    cleaned = re.sub(r"\s+", " ", name or "").strip().strip("\"'<>")
    if not cleaned:
        return None
    return cleaned[:NAME_CHAR_CAP]


def carry_forward_names(
    result: ClusterAnalysisResult,
    previous: Optional[ClusterTopology],
) -> Dict[int, str]:
    """Inherit names from the previous snapshot via centroid matching.

    Pure computation, no LLM. Returns {new_label: name} for every new
    cluster whose centroid matches a named cluster in the previous
    topology above CLUSTER_CENTROID_MATCH_FLOOR.
    """
    from config import CLUSTER_CENTROID_MATCH_FLOOR

    if previous is None or not previous.cluster_names or not result.centroids:
        return {}

    matched, _, _ = _match_centroids(
        previous.centroids, result.centroids, CLUSTER_CENTROID_MATCH_FLOOR
    )
    inherited = {}
    for pair in matched:
        name = previous.cluster_names.get(pair["old_label"])
        if name:
            inherited[pair["new_label"]] = name
    return inherited


def name_clusters(
    result: ClusterAnalysisResult,
    previous: Optional[ClusterTopology],
    llm_router=None,
) -> Dict[int, str]:
    """Produce {label: name} for a fresh analysis result.

    EVERY region goes to the model, every run, named from the memories it
    currently holds. Carry-forward runs first only to supply each region's
    previous name as context and to backfill anything the response omits —
    it is the fallback, not the source.

    Fail-soft in two directions, both of which matter because the call
    covers every region rather than a handful of new ones. A failed call
    leaves every region with its previous name. A truncated response leaves
    the regions it did not reach with theirs. Neither can strip a name that
    already existed, so the worst outcome of this pass is plain
    carry-forward.
    """
    inherited = carry_forward_names(result, previous)
    names = dict(inherited)

    if llm_router is None:
        # The dev-page force-refresh path. Carry-forward only, unchanged.
        if names:
            log_info(
                f"Cluster naming: {len(names)} carried forward, "
                f"{len(result.clusters) - len(names)} unnamed (no LLM router)",
                prefix="🏷️",
            )
        return names

    prompt_parts = ["<regions>"]
    for c in result.clusters:
        previous_name = inherited.get(c.label)
        attr = f' previous_name="{previous_name}"' if previous_name else ""
        prompt_parts.append(
            f'<region label="{c.label}" memory_count="{c.size}"{attr}>'
        )
        for m in c.top_central_memories[:MEMORIES_PER_CLUSTER]:
            prompt_parts.append(f"- {m['content'][:MEMORY_CHAR_CAP]}")
        prompt_parts.append("</region>")
    prompt_parts.append("</regions>")
    prompt_parts.append(
        f"Name all {len(result.clusters)} regions above. One <cluster> line "
        f"per region, same labels. Where a previous_name no longer fits the "
        f"memories shown, replace it."
    )

    try:
        import config as _cfg
        from llm.router import TaskType
        # CLUSTER_NAMING routes to config.CLUSTER_NAMING_MODEL (Gemini Flash
        # when a key is set, Haiku otherwise) at low effort, with a task-scoped
        # failover to Haiku. Thinking is deliberately NOT requested: the
        # Anthropic client would send adaptive thinking, which Haiku rejects,
        # and labels do not need it; on Gemini the effort level alone sets
        # thinking_level. The output cap replaces the 64K default so a
        # runaway reply cannot bill like a real one. temperature=None: an
        # explicit value would reach Gemini, whose 3.x migration guide says
        # explicit low temperatures invite looping — the exact failure the
        # cap exists for. Both clients omit the parameter on None.
        response = llm_router.chat(
            messages=[{"role": "user", "content": "\n".join(prompt_parts)}],
            system_prompt=NAMING_SYSTEM_PROMPT,
            task_type=TaskType.CLUSTER_NAMING,
            max_tokens=_cfg.CLUSTER_NAMING_MAX_TOKENS,
            temperature=None,
        )
    except Exception as e:
        log_error(f"Cluster naming LLM call failed: {e}")
        return names

    if not response.success:
        log_error(f"Cluster naming LLM call failed: {response.error}")
        return names

    valid_labels = {c.label for c in result.clusters}
    returned = 0
    renamed = 0
    for match in _CLUSTER_NAME_RE.finditer(response.text or ""):
        label = int(match.group(1))
        name = _sanitize(match.group(2))
        if label in valid_labels and name:
            if name != inherited.get(label):
                renamed += 1
            names[label] = name
            returned += 1

    # A short response is the failure mode to watch: asking for every name in
    # one reply invites truncation, and the regions it never reached keep
    # their old names, which looks exactly like "nothing needed renaming".
    missing = len(valid_labels) - returned
    if missing > 0:
        log_error(
            f"Cluster naming: model returned {returned} of {len(valid_labels)} "
            f"regions — {missing} kept their previous name. Truncated response?"
        )

    log_info(
        f"Cluster naming: {returned}/{len(valid_labels)} named by model "
        f"({renamed} changed), {len(result.clusters) - len(names)} unnamed",
        prefix="🏷️",
    )
    return names
