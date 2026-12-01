"""
Pattern Project - Region Page Source
The reader half of broad-topic knowledge retrieval.

The turn nominates a region of memory; if that region has a page written for
it, the page is injected as explicitly tangential material. Nothing is
composed here and nothing is selected here — the page was written at
reflection (engine/region_pages.py), and this source only chooses which one,
if any, to hand over.

A page has two parts and is shown as two labelled sections beneath the
framing paragraph: `Standing (written YYYY-MM-DD):`, the settled shape of the
topic, and `Recently:`, what has been going on. A region that has gone quiet
has only the first. Its age is carried by that date and by the missing
second section, and by nothing else: the framing paragraph is already mostly
caveat, and a sentence about staleness would be the most noticeable thing in
the block and the one most likely to be said back to the person.

The mirror image of AssociativeContextSource's pulse gate: associative
context runs ONLY on pulses, because divergent association belongs to
reflection. A standing account of the topic just raised belongs to the turn,
so this source runs on conversation turns and skips pulses (a pulse prompt
makes a poor nomination query, the same reason retrieval is skipped there).

Nomination is by CENTROID, not by member voting, and that is a fit decision
rather than a concession. Member voting exists to dissolve the
elongated-region failure — an atom about one END of a stretched cluster
matches members at that end (engine/seam.py, classify_atom_by_members). That
is a targeting fix for retrieving specific memories. Here the deliverable is
a page about the region AS A WHOLE, so the right question is whether the
query is about the region's center of mass, which is exactly what a centroid
dot product measures. A member-nominated region would hand back a page about
its middle in answer to a query that matched its edge.

The read path also must never call seam.load_member_matrix(): it pulls every
memory embedding out of SQLite and normalizes it. Once per pulse is fine;
once per user turn is the whole corpus off disk before answering.

Injection is conservative by design: one page at a time, a floor of its own
(not the seam's — see REGION_PAGE_SNAP_FLOOR in config.py), priority below
direct recall and below associative context, and framing that offers the
material without asserting it bears on the turn. Every gate producing no
block is normal operation, not failure.

A page that fires is HELD for REGION_PAGE_HOLD_TURNS more conversation turns
(config.py), whether or not those turns nominate it. The model is a person's:
background you called to mind when a topic came up stays in mind for a few
exchanges, and "ha, yeah, that part was a mess" scores nowhere near a
floor that the turn which raised the topic cleared. Nominated again while
held, it appears once and its clock restarts. The hold is a dict on this
source and nothing more; see get_context for its contract.

Every decision worth seeing is written to the read-time log
(region_page_injections) with the prompt that produced it, and read back
on /dev/region-pages. Only the production path logs: the dev surface calls
build_for_query directly, so looking at the feature never shows up as the
feature having fired.
"""

from typing import Optional, Dict, Any, List, Tuple

import numpy as np

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from core.logger import log_info


# A refusal this close to the bar is logged rather than passed over in
# silence. Injections leave a trace in the journal; refusals do not, so a
# floor set too HIGH is invisible in production — indistinguishable from
# "nothing was relevant". This is the only instrument that can tell those
# two apart, and it is the direction worth worrying about for a feature
# whose whole purpose is surfacing loosely-related material.
NEAR_MISS_STRENGTH = 0.80


class RegionPageSource(ContextSource):
    """
    Injects one pre-written region page when the turn is clearly about that
    region, as a clearly-marked possibly-tangential block.

    Pipeline (per conversation turn):
      1. Skip pulses (nomination query would be meaningless).
      2. Chunk the turn into sentence atoms, plus the whole turn as a coarse
         probe — seam.split_sentences, the same atomization nomination uses.
      3. Each probe votes for regions by centroid similarity; votes merge by
         MAX across probes, never sum (a region is nominated because SOME
         part of the turn is strongly about it, and repetition must not
         multiply its mass).
      4. Take each probe's best region above its floor, strongest first,
         up to REGION_PAGE_MAX_PER_TURN.
      5. Look up each one's page in the current snapshot by label; emit
         what is written, or nothing.
      6. Append the pages still held from the last REGION_PAGE_HOLD_TURNS
         turns that this turn did not nominate itself.
    """

    def __init__(self):
        # label -> conversation turns the page is still owed after this one.
        # Labels are arbitrary per snapshot, so the hold is only meaningful
        # under the snapshot it was taken in (_held_snapshot).
        self._held: Dict[int, int] = {}
        self._held_snapshot: Optional[int] = None

    @staticmethod
    def _page_body(page) -> str:
        """One region's page as it appears in the block.

        A row with a recent part and no standing part (a response that
        left the standing paragraph out) is shown unlabelled.
        """
        if not page.standing:
            return page.page or ""
        written = (page.standing_written_at or "")[:10]
        label = f"Standing (written {written}):" if written else "Standing:"
        parts = [f"{label}\n{page.standing}"]
        if page.page:
            parts.append(f"Recently:\n{page.page}")
        return "\n\n".join(parts)

    @property
    def source_name(self) -> str:
        return "region_page"

    @property
    def priority(self) -> int:
        return SourcePriority.REGION_PAGE

    def _probe_regions(
        self, topology, probe: str, use_descriptions: bool
    ) -> Tuple[Dict[int, Tuple[float, float, str]], Optional[Any]]:
        """Score one probe against every region, by centroid and description.

        Two probes, two floors, and the floors are NOT interchangeable. A
        centroid is the mean of its members, which pulls it toward the middle
        of the embedding space and compresses its similarity to anything; a
        description is a short piece of natural language, the same kind of
        object as the query, so it scores higher against the same text. Using
        one floor for both would let a lukewarm description match outrank a
        strong centroid match every time.

        So a region's strength is its similarity as a MULTIPLE OF ITS OWN
        FLOOR, and the two sources compete on that. 1.0 means "exactly at the
        bar"; the best region is the one furthest past its own bar, whichever
        bar that is.

        Returns {label: (strength, raw_sim, source)} for every region scored,
        floor or no floor — the caller decides what qualifies, and the trace
        wants the near misses. Also returns the probe's embedding so the
        caller can avoid embedding it twice.
        """
        from config import REGION_PAGE_SNAP_FLOOR, REGION_PAGE_DESC_FLOOR
        from core.embeddings import get_embedding
        from engine import seam

        scored: Dict[int, Tuple[float, float, str]] = {}

        vec = get_embedding(probe)
        if vec is None:
            return scored, None
        norm = float(np.linalg.norm(vec))
        if norm == 0.0:
            return scored, None
        vec = (vec / norm).astype(np.float32)

        for label, centroid in topology.centroids.items():
            sim = float(np.dot(vec, centroid))
            scored[label] = (sim / REGION_PAGE_SNAP_FLOOR, sim, "centroid")

        if use_descriptions:
            for label, desc_vec in topology.description_embeddings.items():
                sim = float(np.dot(vec, desc_vec))
                strength = sim / REGION_PAGE_DESC_FLOOR
                existing = scored.get(label)
                if existing is None or strength > existing[0]:
                    scored[label] = (strength, sim, "description")

        # seam.nominate_query_regions is the shared centroid path; this
        # duplicates its dot product deliberately rather than calling it,
        # because it returns only the floored top-k and the trace needs the
        # full field. Same vector, same arithmetic.
        del seam

        return scored, vec

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        # Turn-only: the inverse of AssociativeContextSource's gate.
        if session_context.get("is_pulse"):
            return None
        if not user_input or not user_input.strip():
            return None

        from engine import cluster_cache

        topology = cluster_cache.get_topology()
        if topology is None or not topology.cluster_names:
            return None

        # The hold. Contract: a page that fires on turn N is delivered on
        # N+1 .. N+REGION_PAGE_HOLD_TURNS as well; firing again restarts the
        # count. Only conversation turns that reach this line tick it —
        # pulses returned above, so a pulse between two turns costs a held
        # page nothing. A new snapshot drops the hold outright, because its
        # labels no longer name the same regions.
        from config import REGION_PAGE_HOLD_TURNS

        if topology.snapshot_id != self._held_snapshot:
            self._held = {}
            self._held_snapshot = topology.snapshot_id

        # Most recently fired first.
        held = tuple(sorted(self._held, key=lambda label: -self._held[label]))
        block, trace = self.build_for_query(topology, user_input, held=held)
        # The production path is the only one that logs. The dev surface
        # reaches the same nomination through build_for_query directly, so
        # inspecting this feature can never pollute its own record.
        self._record_outcome(trace, user_input)

        fired = {w["label"] for w in trace.get("selected") or []}
        self._held = {label: left - 1 for label, left in self._held.items()
                      if left > 1 and label not in fired}
        if REGION_PAGE_HOLD_TURNS > 0:
            for label in fired:
                self._held[label] = REGION_PAGE_HOLD_TURNS
        return block

    def _record_outcome(self, trace: Dict[str, Any], user_input: str) -> None:
        """Write this turn's decision, and the prompt behind it, to the log.

        Three outcomes are worth a row and the rest are not. An INJECTION is
        the thing itself. A nomination that found NO PAGE says the reader
        wanted a region the writer has nothing for — a writer-side gap, not
        a floor problem, and the two are otherwise indistinguishable from
        the outside. A NEAR MISS says the floor may be the thing standing
        between this feature and working. A turn that came nowhere near any
        region is the overwhelming majority and says nothing; it is not
        recorded, which is what keeps this a log rather than a transcript.

        Everything here is swallowed. A logging failure must not cost the
        user a reply, and cluster_store.record_injection is itself fail-soft
        — this guard covers the trace-shaped surprises rather than the
        write.
        """
        try:
            from engine import cluster_store

            selected = trace.get("selected")
            nominated = trace.get("nominated")
            best = trace.get("best")

            if selected:
                # One row per fired page: a two-page turn is two injections,
                # and the log's rate numbers must say so.
                for winner in selected:
                    cluster_store.record_injection(
                        outcome="injected",
                        prompt=user_input,
                        snapshot_id=winner.get("snapshot_id"),
                        label=winner.get("label"),
                        region_name=winner.get("region"),
                        description=winner.get("description"),
                        similarity=winner.get("sim"),
                        strength=winner.get("strength"),
                        nominated_by=winner.get("source"),
                        page_written_at=winner.get("written_at"),
                        page_kind=winner.get("page_kind"),
                    )
            elif nominated:
                cluster_store.record_injection(
                    outcome="no_page",
                    prompt=user_input,
                    snapshot_id=nominated.get("snapshot_id"),
                    label=nominated.get("label"),
                    region_name=nominated.get("region"),
                    similarity=nominated.get("sim"),
                    strength=nominated.get("strength"),
                    nominated_by=nominated.get("source"),
                )
            elif trace.get("near_miss") and best:
                cluster_store.record_injection(
                    outcome="near_miss",
                    prompt=user_input,
                    snapshot_id=best.get("snapshot_id"),
                    label=best.get("label"),
                    region_name=best.get("region"),
                    similarity=best.get("sim"),
                    strength=best.get("strength"),
                    nominated_by=best.get("source"),
                )
        except Exception as e:
            log_info(f"Region page: read-time log skipped ({e})", prefix="📄")

    def build_for_query(self, topology, user_input: str,
                        use_descriptions: bool = True,
                        held: Tuple[int, ...] = ()):
        """Run nomination -> lookup -> formatting for one query text.

        Split out from get_context so an inspection surface can call it with
        a hypothetical prompt and see exactly what a turn would inject, the
        way AssociativeContextSource.build_from_warmth serves /dev/seams.

        use_descriptions=False runs centroid-only, so the two nomination
        modes can be compared over the same query without editing config.

        held is the labels of pages owed to this turn from earlier ones
        (get_context's hold). They are delivered after this turn's own
        winners, skipping any the turn nominated itself, and do not count
        against REGION_PAGE_MAX_PER_TURN: that cap bounds how many topics
        one turn may open, not how many are in mind. The dev surfaces pass
        none and see a turn in isolation. trace["selected"] stays this
        turn's own fires only; held deliveries are trace["carried"].

        Returns (block_or_None, trace). The trace records the probes, their
        per-region scores with the source that won each, the winner and the
        reason when no block is produced — where mass is lost is the
        diagnostic it exists to show.
        """
        from config import REGION_PAGE_SNAP_FLOOR, REGION_PAGE_DESC_FLOOR
        from engine import seam, cluster_store

        # `nominated` is set as soon as a region clears its floor, whether or
        # not a page turns up for it; `selected` only when one does. Keeping
        # them separate is what lets the log tell a floor problem (nothing
        # nominated) from a writer-side gap (nominated, nothing written).
        # `best` is the top region when nothing qualified at all.
        trace: Dict[str, Any] = {
            "probes": [], "votes": [], "nominated": None, "selected": None,
            "best": None, "reason": None,
            "floors": {"centroid": REGION_PAGE_SNAP_FLOOR,
                       "description": REGION_PAGE_DESC_FLOOR},
        }

        text = user_input.strip()
        sentences = seam.split_sentences(text)
        probes: List[str] = list(sentences) if len(sentences) > 1 else []
        probes.append(text)

        # MAX-merge across probes, not sum: the same rule nomination uses
        # everywhere else. A region is nominated because SOME part of the
        # turn is strongly about it, and repetition must not multiply mass.
        merged: Dict[int, Tuple[float, float, str]] = {}
        # Each probe's own top region, when it cleared its floor. This is
        # the multi-topic information the MAX-merge below destroys: a
        # three-sentence turn has three winners, and merging first meant
        # only the global best could ever fire. Probe winners are the unit
        # of delivery; the merge survives for the trace and the no-block
        # diagnostics.
        probe_winners: Dict[int, Tuple[float, float, str]] = {}
        for probe in probes:
            try:
                scored, _vec = self._probe_regions(
                    topology, probe, use_descriptions
                )
            except Exception as e:
                # Fail-soft, but never silent: a probe that dies takes its
                # region's only chance of being nominated with it, and an
                # empty score dict is indistinguishable from "nothing
                # matched" at every layer above here.
                log_info(f"Region page: probe failed ({e}) — "
                         f"{probe[:40]!r} contributes nothing", prefix="📄")
                scored = {}
            trace["probes"].append({
                "text": probe,
                "scores": [
                    {"label": int(label),
                     "region": topology.cluster_names.get(label),
                     "strength": round(strength, 4),
                     "sim": round(sim, 4),
                     "source": source}
                    for label, (strength, sim, source) in
                    sorted(scored.items(), key=lambda i: -i[1][0])[:8]
                ],
            })
            for label, entry in scored.items():
                existing = merged.get(label)
                if existing is None or entry[0] > existing[0]:
                    merged[label] = entry
            if scored:
                top_label = max(scored, key=lambda l: scored[l][0])
                top_entry = scored[top_label]
                if top_entry[0] >= 1.0:
                    prior = probe_winners.get(top_label)
                    if prior is None or top_entry[0] > prior[0]:
                        probe_winners[top_label] = top_entry

        trace["votes"] = [
            {"label": int(label), "region": topology.cluster_names.get(label),
             "strength": round(strength, 4), "sim": round(sim, 4),
             "source": source}
            for label, (strength, sim, source) in
            sorted(merged.items(), key=lambda i: -i[1][0])[:8]
        ]

        # Strength is a multiple of the source's own floor, so 1.0 is the bar
        # for either of them.
        qualified = {label: entry for label, entry in merged.items()
                     if entry[0] >= 1.0}
        if not qualified:
            best_label = max(merged, key=lambda l: merged[l][0]) if merged else None
            trace["reason"] = (
                f"no region cleared its floor "
                f"(centroid {REGION_PAGE_SNAP_FLOOR}, "
                f"description {REGION_PAGE_DESC_FLOOR})"
            )
            if best_label is not None:
                strength, sim, src = merged[best_label]
                trace["reason"] += f"; best was {sim:.3f} by {src}"
                trace["best"] = {
                    "label": int(best_label),
                    "region": topology.cluster_names.get(best_label),
                    "sim": round(sim, 4),
                    "strength": round(strength, 4),
                    "source": src,
                    "snapshot_id": topology.snapshot_id,
                }
                trace["near_miss"] = strength >= NEAR_MISS_STRENGTH
                if strength >= NEAR_MISS_STRENGTH:
                    name = (topology.cluster_names.get(best_label)
                            or f"label {best_label}")
                    log_info(
                        f"Region page: NEAR MISS — '{name}' at {src} {sim:.3f} "
                        f"(x{strength:.2f}, needed x1.00). Nothing injected.",
                        prefix="📄",
                    )
            if not held:
                return None, trace

        from config import REGION_PAGE_MAX_PER_TURN

        # Candidates are each probe's winner, deduped by region, strongest
        # first. A dark candidate (nothing written on its row) yields its slot to
        # the next rather than silencing the turn: a three-sentence turn
        # whose global best is dark must not lose the second sentence's
        # winner, which may have a page and sit only just behind.
        candidates = sorted(
            probe_winners.items(), key=lambda item: -item[1][0]
        )
        winners: List[Tuple[int, Tuple[float, float, str], Any]] = []
        dark: List[Tuple[int, Tuple[float, float, str]]] = []
        for label, entry in candidates:
            if len(winners) >= REGION_PAGE_MAX_PER_TURN:
                break
            # An unnamed region can still have a page: it is retrieved by
            # label, and the block presents the description, not the name.
            try:
                region_page = cluster_store.get_region_page(
                    topology.snapshot_id, label
                )
            except Exception as e:
                # A lookup failure must not wear the costume of dormancy.
                log_info(f"Region page: page lookup failed for label "
                         f"{label} ({e}) — treating as dark", prefix="📄")
                region_page = None
            if region_page is None:
                dark.append((label, entry))
            else:
                winners.append((label, entry, region_page))

        def _region_view(label, entry):
            strength, sim, source = entry
            return {
                "label": int(label),
                "region": (topology.cluster_names.get(label)
                           or f"region {label}"),
                "sim": round(sim, 4),
                "strength": round(strength, 4),
                "source": source,
                "snapshot_id": topology.snapshot_id,
            }

        trace["dark"] = [_region_view(l, e) for l, e in dark]
        if dark:
            trace["nominated"] = trace["dark"][0]

        # Pages owed from earlier turns. A held page whose row has gone
        # (or whose lookup fails) is skipped; its clock runs out regardless.
        fresh_labels = {label for label, _, _ in winners}
        carried: List[Tuple[int, Any]] = []
        for label in held:
            if label in fresh_labels:
                continue
            try:
                held_page = cluster_store.get_region_page(
                    topology.snapshot_id, label)
            except Exception as e:
                log_info(f"Region page: held page lookup failed for label "
                         f"{label} ({e}) — skipped", prefix="📄")
                held_page = None
            if held_page is not None:
                carried.append((label, held_page))
        trace["carried"] = [
            {"label": int(label),
             "region": topology.cluster_names.get(label) or f"region {label}",
             "description": pg.description}
            for label, pg in carried
        ]

        if dark and not winners:
            names = ", ".join(f"'{d['region']}'" for d in trace["dark"])
            trace["reason"] = (
                f"nominated {len(dark)} region(s) — {names} — but none has "
                f"anything written in snapshot {topology.snapshot_id}: no "
                f"standing part yet, and nothing recent"
            )
            log_info(
                f"Region page: nominated {names} — no page", prefix="📄"
            )
        if not winners and not carried:
            return None, trace

        if winners:
            log_info(
                "Region page: injecting " + ", ".join(
                    f"'{topology.cluster_names.get(l) or l}' "
                    f"({e[2]} {e[1]:.3f})" for l, e, _ in winners
                ),
                prefix="📄"
            )
        if carried:
            log_info(
                "Region page: holding " + ", ".join(
                    f"'{topology.cluster_names.get(l) or l}'"
                    for l, _ in carried
                ),
                prefix="📄"
            )
        # page_kind: "standing" is a quiet region's standing part alone;
        # "full" has a recent part. written_at is the age of what was shown.
        trace["selected"] = [
            dict(_region_view(l, e),
                 description=pg.description,
                 written_at=pg.written_at or pg.standing_written_at,
                 page_kind="full" if pg.page else "standing")
            for l, e, pg in winners
        ] or None

        # What the block shows: this turn's own pages, then the held ones.
        # The framing below is under contract (PROMPT_CONTRACTS.md) and is
        # the same for both.
        pages = [pg for _, _, pg in winners] + [pg for _, pg in carried]

        # The file caveat is not hedging for its own sake. Files reach a page
        # through batch_id, and a batch covers a stretch of conversation
        # rather than a topic — so a page about someone's garden can truthfully
        # name a file about something else entirely that was edited during
        # the same session. Tightening the join is deferred; saying so in the
        # block is the cheap correction, and the honest one.
        #
        # Framing carries the whole design decision. A page delivered as
        # "here is what this topic is about" claims more than the retrieval
        # that produced it can support: nothing here established that the
        # region bears on the turn beyond one similarity score, and a model
        # under coherence pressure will build a connection to whatever it is
        # handed. The description is the honest label — it says what the
        # page is about, so the page can be discarded without reading it.
        if len(pages) == 1:
            only = pages[0]
            lines = [
                "<topic_background>",
                f"Standing background on one region of your memory — "
                f"\"{only.description}\" — written during an earlier "
                f"reflection, not retrieved in answer to anything. It surfaced "
                f"because the turn is broadly near this territory, which is NOT "
                f"the same as it being relevant: no connection to what was "
                f"actually asked has been established. Use it if it genuinely "
                f"bears on the turn. Ignoring it entirely costs nothing, and "
                f"stretching to connect it costs a great deal. Any file paths "
                f"named below were touched during the same stretch of "
                f"conversation as these memories, which is weaker than being "
                f"about this topic — a file may well have nothing to do with it.",
                "",
                self._page_body(only),
                "</topic_background>",
            ]
        else:
            # Multiple pages fire only when different SENTENCES of the turn
            # each won a different region — the count is read off the turn's
            # own structure, never chosen. The extra framing sentence exists
            # because two juxtaposed pages invite a new confabulation: a
            # connection between the pages themselves.
            count_word = {2: "two", 3: "three"}.get(len(pages),
                                                    str(len(pages)))
            lines = [
                "<topic_background>",
                f"Standing background on {count_word} regions of your memory, "
                f"each written during an earlier reflection, not retrieved in "
                f"answer to anything. Each surfaced because a different part "
                f"of the turn is broadly near its territory, which is NOT the "
                f"same as it being relevant: no connection to what was "
                f"actually asked has been established. These are separate "
                f"territories that separate parts of the turn happened to "
                f"approach — no connection between them is implied either. "
                f"Use any of it only if it genuinely bears on the turn. "
                f"Ignoring all of it costs nothing, and stretching to connect "
                f"any of it costs a great deal. Any file paths named below "
                f"were touched during the same stretch of conversation as the "
                f"memories beside them, which is weaker than being about that "
                f"topic — a file may well have nothing to do with it.",
            ]
            for pg in pages:
                lines.append("")
                lines.append(f"[\"{pg.description}\"]")
                lines.append(self._page_body(pg))
            lines.append("</topic_background>")

        block = ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            metadata={
                "regions": [w["region"] for w in trace["selected"] or []],
                "labels": [w["label"] for w in trace["selected"] or []],
                "count": len(pages),
                "nominated_by": [w["source"]
                                 for w in trace["selected"] or []],
                "carried_labels": [c["label"] for c in trace["carried"]],
            },
            # The bytes change whenever the nominated region changes, which
            # is per-turn behaviour. System-placed content precedes the
            # messages array, so churn there voids the prompt cache for the
            # whole history behind it, every turn — see base.py.
            placement="live_message",
        )
        return block, trace
