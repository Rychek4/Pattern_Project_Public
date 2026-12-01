"""Pattern Project - Region Pages

The writer half of broad-topic knowledge retrieval. At each reflective pulse,
regions of the cluster topology get up to three things written in one LLM
call:

  - a **description**: one line saying what the region IS. The string a query
    is matched against at read time.
  - a **standing** part: the settled shape of the topic, written to be read
    months later. The topic, never the news.
  - a **recent** part: what has been going on in the region lately, drawn
    broadly rather than from its newest corner.

The division matters and is stated in the prompt: without it each part drifts
into the others. All are written in the same call because the description is
the page's index entry — written by separate passes, a query could match a
description of one vintage and retrieve a page of another.

**Two lifespans.** The recent part exists only while a region is active. The
standing part survives: cluster_store.carry_forward_pages copies it onto each
new snapshot's row, so a region that has gone quiet keeps a paragraph that
makes no claim about this week, and loses the one that did. Without the
standing part a quiet region would have nothing to say at all.

**Reflection-time, never retrieval-time.** Generating a page when a query
arrives would skip this module entirely and measure a different, worse
feature: a summarizer with a fresh query in front of it, rather than a
standing account of a region the model can be handed. The whole premise is
that the page was written without knowing what would be asked.

**Working data for the recent part**, all joined through `batch_id` — the
seam that already ties memories, the narrative timeline and the document
touch log together:

  - the region's memories inside REGION_PAGE_WINDOW_DAYS
  - the narrative entries those memories' batches produced
  - the document touches stamped with those same batches — path, title, kind,
    date. **Metadata only.** A page speaks in memory voice, so file content
    (gists, bodies) may not reach it; a touch, by contrast, is a lived event
    carrying the extractor's batch stamp and sits inside Rule 1 rather than
    beside it. See the two rules in memory/document_registry.py.

**Working data for the standing part.** The region's previous standing
paragraph when it has one, to be revised. Otherwise
REGION_PAGE_STANDING_SAMPLE memories spread across the region's history
before the window, because a first standing paragraph written from the window alone
would describe a region by whatever it caught this fortnight.

**Active = has memories in the window.** There is no separate "took on new
memories since the last pulse" counter. A region with no working data gets no
recent part, and keeps the standing part carried onto its row. A region with
neither is offered to the writer for a standing part alone, at most
REGION_PAGE_STANDING_BACKFILL_PER_PULSE per pulse, largest first.

Shape copied from engine/participant_descriptions.py — one call over many
entities, XML blocks out, per-block fail-soft parsing — and so is the standing
part's rule about time. Posture copied from engine/cluster_naming.py —
reflection-time, router-driven, everything swallowed so a failure here cannot
take the pulse down with it.
"""

import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from core.logger import log_info, log_error


# Per-item caps inside one region's working data. Memory contents are the
# bulk of the prompt; narrative sentences are already short.
MEMORY_CHAR_CAP = 400
NARRATIVE_CHAR_CAP = 400
DESCRIPTION_CHAR_CAP = 200
# A bound on a runaway reply, not the length instruction: the prompt asks for
# at most 120 words.
STANDING_CHAR_CAP = 1200


SYSTEM_PROMPT = """\
You are writing about regions of your own memory. Each region is a cluster of \
related memories that formed naturally from your accumulated experience — \
nobody designed these groupings; they emerged from what you've lived and \
discussed.

For each region you will see material from it. Most come with recent \
material: memories, the narrative sentences from the episodes those memories \
came from, and any files you touched during those same episodes. Write three \
things per region.

<description> — ONE line naming what this region is about. Durable: it should \
still be true months from now, so describe the territory, not this week's \
events. Concrete over abstract — "the memory system's clustering work" not \
"technical projects". This line is how a future question finds the region, so \
it should read like what someone would say if they were raising the topic.

<standing> — At most 120 words, in your own voice, on what this region is: \
who and what is in it, the settled shape of it, how it tends to come up. \
Write about the topic, never the news. No events, no dates, and no "today", \
"this week", "currently" or "recently": this paragraph will be read months \
after you write it, possibly long after anything new has happened here, and \
a line that was true for one week becomes a false one. If something topical \
matters, state it as a tendency ("she works on the garden most weekends through \
the summer"), not as a happening. Do not name file paths. Where you are given a \
<previous_standing>, keep what is still true and change only what the \
material shows has changed. Where you are given <sample_memories> instead, \
they are drawn from across the region's earlier history: use them for the \
shape of the region, not as news.

<recent> — Up to roughly 220 words on what has recently been going on in this \
region, in your own voice, first person, present tense where natural. Draw \
ACROSS the material rather than retelling the newest item or the most \
dramatic one: someone reading this should come away knowing the current state \
of this part of your life, including the parts that are quiet or unresolved. \
Where a file was created or edited during one of these episodes, you may name \
it by path — but you have not read those files here, so do not describe their \
contents.

The description is the territory, the standing paragraph is its settled \
shape, and the recent section is what is happening in it. Do not spend one \
re-explaining another.

If a region's recent material is thin, write a short recent section and say \
so plainly. Brevity is fine. Inventing continuity is not.

A region marked standing_only="true" has had nothing new lately and comes \
with sample memories alone. Write its <description> and <standing>, and \
leave <recent> out.

Output exactly one block per region, in this format and nothing else:

<region label="N">
<description>one line</description>
<standing>the standing paragraph</standing>
<recent>what has been going on</recent>
</region>

Do not include commentary, headings, or prose outside the region blocks."""


_REGION_RE = re.compile(
    r'<region\s+label="(-?\d+)"\s*>(.*?)</region>', re.DOTALL | re.IGNORECASE
)
_DESCRIPTION_RE = re.compile(
    r"<description\s*>(.*?)</description>", re.DOTALL | re.IGNORECASE
)
_STANDING_RE = re.compile(
    r"<standing\s*>(.*?)</standing>", re.DOTALL | re.IGNORECASE
)
_RECENT_RE = re.compile(r"<recent\s*>(.*?)</recent>", re.DOTALL | re.IGNORECASE)


def generate_region_pages(snapshot_id: int, topology, llm_router) -> int:
    """Write descriptions and pages for the regions of a snapshot that need it.

    Called from the reflective pulse after cluster_cache.populate() has
    persisted and named the snapshot and carried standing parts onto its
    rows. Returns the number of regions written.

    No-ops (returns 0) when the feature is off, the topology is missing, no
    region needs writing, or the LLM call fails. Every one of those is
    normal, and none of them costs a region its carried standing part.
    """
    from config import REGION_PAGE_ENABLED

    if not REGION_PAGE_ENABLED:
        return 0
    if topology is None or not getattr(topology, "snapshot_id", None):
        log_info("Region pages: no persisted snapshot — nothing to write",
                 prefix="📄")
        return 0

    blocks = _build_region_blocks(snapshot_id, topology.cluster_names)
    if not blocks:
        log_info("Region pages: no region has material in the window", prefix="📄")
        return 0

    from config import REGION_PAGE_BATCH_SIZE
    batch_size = max(1, REGION_PAGE_BATCH_SIZE)
    batches = [blocks[i:i + batch_size] for i in range(0, len(blocks), batch_size)]

    # One call per batch. A single call for every region is bounded by one
    # response's output ceiling, thinking included: offered too many regions
    # at once the writer stops short, and the shortfall falls on the
    # standing-only tail at the end of the prompt, which the backfill then
    # re-offers largest-first every pulse. Each batch is
    # parsed on its own, so a failed or truncated batch costs only its own
    # regions.
    parsed: Dict[int, Tuple[str, Optional[str], Optional[str]]] = {}
    for index, batch in enumerate(batches, start=1):
        parsed.update(_write_batch(batch, llm_router, index, len(batches)))

    standing_only = {b["label"] for b in blocks if b["standing_only"]}
    if not parsed:
        log_error("Region pages: response carried no usable region blocks")
        return 0

    from engine import cluster_store
    try:
        written = cluster_store.set_region_pages(snapshot_id, parsed)
    except Exception as e:
        log_error(f"Region pages: persistence failed: {e}")
        return 0

    # The cached topology was loaded before this ran, so it has none of the
    # description vectors just stored. Without this the reader matches on
    # centroids alone until the process restarts.
    try:
        from engine import cluster_cache
        cluster_cache.refresh_topology()
    except Exception as e:
        log_error(f"Region pages: topology refresh failed: {e}")

    log_info(
        f"Region pages: {len(blocks) - len(standing_only)} active region(s), "
        f"{len(standing_only)} standing-only, {len(parsed)} written, "
        f"{written} row(s) updated ({len(batches)} call(s))",
        prefix="📄",
    )
    return written


def _write_batch(
    batch: List[Dict[str, Any]], llm_router, index: int, total: int,
) -> Dict[int, Tuple[str, Optional[str], Optional[str]]]:
    """Write one batch of regions. Returns what parsed; {} on any failure."""
    try:
        from llm.router import TaskType
        # REGION_PAGES routes to config.REGION_PAGE_MODEL at
        # REGION_PAGE_THINKING_EFFORT. thinking_enabled=True is what makes the
        # effort reach the request: omitted, Opus 5 / Sonnet 5 run adaptive
        # thinking at the model default and the config knob is inert.
        response = llm_router.chat(
            messages=[{"role": "user", "content": _build_prompt(batch)}],
            system_prompt=SYSTEM_PROMPT,
            task_type=TaskType.REGION_PAGES,
            temperature=0.7,
            thinking_enabled=True,
        )
    except Exception as e:
        log_error(f"Region pages: LLM call failed (batch {index}/{total}): {e}")
        return {}

    if not response.success:
        log_error(f"Region pages: LLM call failed (batch {index}/{total}): "
                  f"{response.error}")
        return {}

    valid_labels = {b["label"] for b in batch}
    standing_only = {b["label"] for b in batch if b["standing_only"]}
    parsed = _parse_region_blocks(response.text, valid_labels, standing_only)

    stop_reason = str(getattr(response, "stop_reason", "") or "")
    if "max" in stop_reason.lower() or "length" in stop_reason.lower():
        log_error(
            f"Region pages: batch {index}/{total} hit the output limit "
            f"(stop_reason={stop_reason}); {len(parsed)} of {len(batch)} "
            f"region(s) parsed — lower REGION_PAGE_BATCH_SIZE"
        )
    elif len(parsed) < len(batch):
        log_info(
            f"Region pages: batch {index}/{total} returned {len(parsed)} of "
            f"{len(batch)} region(s)",
            prefix="📄",
        )
    return parsed


def _build_region_blocks(
    snapshot_id: int, cluster_names: Dict[int, str]
) -> List[Dict[str, Any]]:
    """Gather working data for every region the writer should see.

    Two kinds of block. An ACTIVE region has memories in the window (the
    window is applied in SQL, and is the activity gate) and gets all three
    parts written. A STANDING-ONLY region has nothing in the window and no
    standing part on its row, and is offered for a description and a standing
    part alone, capped per pulse and largest first. A quiet region that
    already carries a standing part is not in the result at all: it has
    nothing new to say and nothing missing.

    Every block needs something to write its standing part from: the
    previous standing paragraph when the row carries one, otherwise a sample
    spread across the region's whole history.

    An unnamed region is written like any other. Pages are retrieved by
    label, and the block presents the description rather than the name, so a
    region the naming pass missed is still perfectly usable.
    """
    from config import (REGION_PAGE_WINDOW_DAYS, REGION_PAGE_MAX_MEMORIES,
                        REGION_PAGE_STANDING_SAMPLE,
                        REGION_PAGE_STANDING_BACKFILL_PER_PULSE)

    rows = _load_windowed_memories(snapshot_id, REGION_PAGE_WINDOW_DAYS)

    by_label: Dict[int, List[Any]] = {}
    for row in rows:
        label = row["label"]
        if label is None or label == -1:
            continue
        by_label.setdefault(label, []).append(row)

    state = _load_standing_state(snapshot_id)
    quiet_without_standing = sorted(
        (label for label, entry in state.items()
         if not entry["standing"] and label not in by_label and label != -1),
        key=lambda label: -state[label]["size"],
    )[:max(0, REGION_PAGE_STANDING_BACKFILL_PER_PULSE)]

    needs_sample = [label for label in by_label
                    if not state.get(label, {}).get("standing")]
    needs_sample.extend(quiet_without_standing)
    samples = _load_standing_samples(
        snapshot_id, needs_sample, REGION_PAGE_STANDING_SAMPLE,
        _window_cutoff(REGION_PAGE_WINDOW_DAYS),
    )

    batch_ids = {row["batch_id"] for row in rows if row["batch_id"]}
    narratives = _load_narratives(batch_ids)
    files_by_batch = _load_batch_files(batch_ids)

    blocks: List[Dict[str, Any]] = []
    for label, memories in by_label.items():
        # Newest first, then capped: the cap bounds the worst case rather
        # than doing routine selection, and breadth across the window is the
        # prompt's job rather than a ranking decision made here.
        memories = memories[:REGION_PAGE_MAX_MEMORIES]
        label_batches = [m["batch_id"] for m in memories if m["batch_id"]]

        seen_narrative = set()
        region_narratives = []
        for batch_id in label_batches:
            entry = narratives.get(batch_id)
            if entry and entry not in seen_narrative:
                seen_narrative.add(entry)
                region_narratives.append(entry)

        previous = state.get(label, {})
        blocks.append({
            "label": label,
            "name": cluster_names.get(label),
            "memories": [m["content"] for m in memories],
            "narratives": region_narratives,
            "files": _collect_files(label_batches, files_by_batch),
            "standing_only": False,
            "previous_standing": previous.get("standing"),
            "previous_standing_written": previous.get("written_at"),
            "sample": samples.get(label, []),
        })

    blocks.sort(key=lambda b: -len(b["memories"]))

    for label in quiet_without_standing:
        sample = samples.get(label, [])
        if not sample:
            continue
        blocks.append({
            "label": label,
            "name": cluster_names.get(label),
            "memories": [],
            "narratives": [],
            "files": [],
            "standing_only": True,
            "previous_standing": None,
            "previous_standing_written": None,
            "sample": sample,
        })
    return blocks


def _load_standing_state(snapshot_id: int) -> Dict[int, Dict[str, Any]]:
    """label -> {size, standing, written_at} for every region in the snapshot.

    Read after carry-forward has run, so `standing` is what the region
    brought with it from earlier snapshots, if anything. Fail-soft to {},
    which means no previous paragraphs and no backfill this pulse.
    """
    from core.database import get_database

    try:
        rows = get_database().execute(
            "SELECT label, size, standing, standing_written_at "
            "FROM cluster_definitions WHERE snapshot_id = ?",
            (snapshot_id,),
            fetch=True,
        ) or []
    except Exception as e:
        log_error(f"Region pages: standing state query failed: {e}")
        return {}
    return {
        int(row["label"]): {
            "size": row["size"] or 0,
            "standing": row["standing"],
            "written_at": row["standing_written_at"],
        }
        for row in rows
    }


def _load_standing_samples(
    snapshot_id: int, labels: List[int], per_region: int, before: str
) -> Dict[int, List[str]]:
    """label -> memories spread evenly across that region's earlier history.

    Oldest to newest, evenly spaced, so the sample shows what the region has
    been over its life and not what it was last. No ranking and no
    embeddings: the point is breadth across time, which position gives.

    Only memories from before the window (`before` is its cutoff). The
    window's own memories are already in the block as recent material, and
    showing them again under this heading would hand the standing part this
    fortnight's news as if it were the region's shape. A region whose every
    memory is inside the window has no sample, and its first standing part
    is written from the recent material, which is all there is.
    """
    from core.database import get_database

    if not labels or per_region <= 0:
        return {}
    placeholders = ",".join("?" * len(labels))
    try:
        rows = get_database().execute(
            f"""
            SELECT a.label AS label, m.content AS content
            FROM memory_cluster_assignments a
            JOIN memories m ON m.id = a.memory_id
            WHERE a.snapshot_id = ?
              AND a.label IN ({placeholders})
              AND COALESCE(m.source_timestamp, m.created_at) <= ?
            ORDER BY COALESCE(m.source_timestamp, m.created_at) ASC
            """,
            (snapshot_id, *[int(label) for label in labels], before),
            fetch=True,
        ) or []
    except Exception as e:
        log_error(f"Region pages: standing sample query failed: {e}")
        return {}

    by_label: Dict[int, List[str]] = {}
    for row in rows:
        by_label.setdefault(int(row["label"]), []).append(row["content"])
    return {label: _spread(contents, per_region)
            for label, contents in by_label.items()}


def _spread(items: List[Any], count: int) -> List[Any]:
    """`count` items evenly spaced through `items`, ends included."""
    total = len(items)
    if total <= count:
        return list(items)
    if count == 1:
        return [items[total // 2]]
    picks = sorted({round(i * (total - 1) / (count - 1)) for i in range(count)})
    return [items[i] for i in picks]


def _window_cutoff(window_days: int) -> str:
    return (datetime.now() - timedelta(days=window_days)).isoformat()


def _load_windowed_memories(snapshot_id: int, window_days: int) -> List[Any]:
    """Memories assigned in this snapshot whose episode falls in the window.

    source_timestamp is when the episode happened; created_at is when
    extraction ran. COALESCE prefers the former — a batch extracted late
    should date from the conversation, not from the extraction.
    """
    from core.database import get_database

    cutoff = _window_cutoff(window_days)
    try:
        return get_database().execute(
            """
            SELECT a.label AS label, m.content AS content, m.batch_id AS batch_id
            FROM memory_cluster_assignments a
            JOIN memories m ON m.id = a.memory_id
            WHERE a.snapshot_id = ?
              AND a.label != -1
              AND COALESCE(m.source_timestamp, m.created_at) > ?
            ORDER BY COALESCE(m.source_timestamp, m.created_at) DESC
            """,
            (snapshot_id, cutoff),
            fetch=True,
        ) or []
    except Exception as e:
        log_error(f"Region pages: windowed memory query failed: {e}")
        return []


def _load_narratives(batch_ids) -> Dict[str, str]:
    """batch_id -> narrative sentence, for whatever resolves. Fail-soft."""
    if not batch_ids:
        return {}
    try:
        from memory.narrative_store import get_narrative_store
        store = get_narrative_store()
    except Exception as e:
        log_error(f"Region pages: narrative store unavailable: {e}")
        return {}

    out: Dict[str, str] = {}
    for batch_id in batch_ids:
        try:
            entry = store.get_entry_by_batch_id(batch_id)
        except Exception:
            continue
        if entry:
            out[batch_id] = entry
    return out


def _load_batch_files(batch_ids) -> Dict[str, List[Any]]:
    """batch_id -> BatchFile list. Metadata only, and gated with provenance.

    Nothing here reads file content: BatchFile carries path, title, touch
    kind and counts. A touch is a lived event stamped by the extractor, which
    is why it may reach a page at all (Rule 1); a gist could not (Rule 2).
    """
    from config import DOC_PROVENANCE_ENABLED

    if not batch_ids or not DOC_PROVENANCE_ENABLED:
        return {}
    try:
        from memory.document_registry import get_document_registry
        return get_document_registry().get_batch_files(sorted(batch_ids)) or {}
    except Exception as e:
        log_error(f"Region pages: batch file lookup failed: {e}")
        return {}


def _collect_files(batch_ids: List[str], files_by_batch: Dict[str, List[Any]]):
    """Dedupe this region's touched files by path, mutations ranked first."""
    from config import REGION_PAGE_MAX_FILES

    best: Dict[str, Any] = {}
    for batch_id in batch_ids:
        for bf in files_by_batch.get(batch_id, []):
            existing = best.get(bf.path)
            if existing is None or (bf.is_mutation and not existing.is_mutation):
                best[bf.path] = bf
    ranked = sorted(best.values(), key=lambda f: (not f.is_mutation, f.path))
    return ranked[:REGION_PAGE_MAX_FILES]


def _build_prompt(blocks: List[Dict[str, Any]]) -> str:
    parts = ["<regions>"]
    for block in blocks:
        parts.append(_format_region_input(block))
    parts.append("</regions>")
    parts.append(
        "Write one <region> block per region above, in the same order, using "
        "the same labels. Follow the format in the system prompt exactly."
    )
    return "\n".join(parts)


def _format_region_input(block: Dict[str, Any]) -> str:
    name_attr = f' current_name="{block["name"]}"' if block["name"] else ""
    only_attr = ' standing_only="true"' if block["standing_only"] else ""
    lines = [f'<region_input label="{block["label"]}"{name_attr}{only_attr}>']

    if block["narratives"]:
        lines.append("<episodes>")
        for entry in block["narratives"]:
            lines.append(f"- {entry[:NARRATIVE_CHAR_CAP]}")
        lines.append("</episodes>")

    if not block["standing_only"]:
        lines.append("<recent_memories>")
        for content in block["memories"]:
            lines.append(f"- {content[:MEMORY_CHAR_CAP]}")
        lines.append("</recent_memories>")

    if block["files"]:
        lines.append("<files_touched_during_those_episodes>")
        for bf in block["files"]:
            title = f' — "{bf.title}"' if bf.title else ""
            lines.append(f"- {bf.path}{title} ({bf.kind})")
        lines.append("</files_touched_during_those_episodes>")

    if block["previous_standing"]:
        written = (block["previous_standing_written"] or "")[:10]
        written_attr = f' written="{written}"' if written else ""
        lines.append(f"<previous_standing{written_attr}>")
        lines.append(block["previous_standing"])
        lines.append("</previous_standing>")
    elif block["sample"]:
        lines.append("<sample_memories>")
        for content in block["sample"]:
            lines.append(f"- {content[:MEMORY_CHAR_CAP]}")
        lines.append("</sample_memories>")

    lines.append("</region_input>")
    return "\n".join(lines)


def _parse_region_blocks(
    text: str, valid_labels: set, standing_only: set = frozenset()
) -> Dict[int, Tuple[str, Optional[str], Optional[str]]]:
    """Extract {label: (description, standing, recent)}. Per-block fail-soft.

    A description is required: without one the region can never be nominated
    by what it says it is. Standing and recent are each optional and at least
    one must be present. A missing standing part is not an error, because the
    store leaves a carried one in place; a missing recent part means the
    region has no recent part.

    For a region offered standing-only, any recent section is discarded. It
    was shown no recent material, so whatever it wrote there is invented.
    """
    out: Dict[int, Tuple[str, Optional[str], Optional[str]]] = {}
    for match in _REGION_RE.finditer(text or ""):
        try:
            label = int(match.group(1))
        except ValueError:
            continue
        if label not in valid_labels:
            continue

        body = match.group(2)
        description_match = _DESCRIPTION_RE.search(body)
        if not description_match:
            continue
        description = re.sub(r"\s+", " ", description_match.group(1)).strip()
        if not description:
            continue

        standing_match = _STANDING_RE.search(body)
        standing = standing_match.group(1).strip() if standing_match else ""
        recent_match = _RECENT_RE.search(body)
        recent = recent_match.group(1).strip() if recent_match else ""
        if label in standing_only:
            recent = ""
        if not standing and not recent:
            continue

        out[label] = (
            description[:DESCRIPTION_CHAR_CAP],
            standing[:STANDING_CHAR_CAP] or None,
            recent or None,
        )
    return out
