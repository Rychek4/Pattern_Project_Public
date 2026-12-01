"""
Pattern Project - Walk Context Source
Moments near what recall returned, reached by walking the memory graph.

This is a separate perspective on the store, not a better ranker. Recall
says "this matched what you asked"; Scenes say "and here is the moment it
came from"; this source says "here are the OTHER moments the conversation
has been near — the evening a similar thing was said, the stretch before or
after, what else was in the room." Nothing here is merged into recall's
ranking, no score crosses between the two, and recall's own output is
untouched. The only contract with recall is the `recall_seeds` key it leaves
in session_context (plain (id, score) pairs, the warmth-adjusted scores that
ranked them), which seeds the walk.

THE UNIT IS THE MOMENT

Ranked memory by memory, the walk returns what recall and Scenes already
have: the resemblance tail, and the rest of the seeds' own batches.
Everything one step out has an owner. What only a walk reaches is two steps
out, and those memories never rank because their water is split across a
whole batch. So the walk ranks BATCHES by the non-seed
mass that pooled on them, excludes the seeds' own batches (the Scene's job),
and presents each surviving batch as a moment: the narrative sentence
extraction already wrote for it as the header, a calendar date, its members
underneath. A moment sorts itself — it has a sequence and a date — so the
block is in time order and the only thing mass decides is which moments
made the cut. Memories with no batch cannot join a moment and ride below
the moments as dated singles, each labelled by the route that delivered it.

Framing carries the design decision, as it does for seams and region pages:
proximity is established, the relationship is not, and a model under
coherence pressure will invent one if the block implies it. A sentence
describes a STRETCH of conversation, not a topic, so a moment's header may
mention a thread the turn is not about; the framing says so. Empty is a
legitimate result, and a common one: a turn whose only nearby
moments are the ones recall already found has nothing for the walk to add.

Gates, in order:
  1. Pulses are skipped (recall skips them, so there are no seeds).
  2. No `recall_seeds` key: recall did not run; nothing to do, nothing to
     log. An empty list means recall ran and returned nothing — no walk,
     and that is recall's story, so it is not logged either.
  3. No graph (cold and unbuildable): logged as no_graph.
  4. No seed in the graph (all extracted since the last build): logged as
     no_seeds_in_graph, which is not a floor problem and must not read as one.
  5. The walk. Top MEMORY_WALK_LOG_MOMENTS moments and MEMORY_WALK_LOG_CANDIDATES
     singles are logged; those carrying at least MEMORY_WALK_MOMENT_MIN_SHARE
     of the walk's water (the same share that defines "reached"), capped at
     MEMORY_WALK_MAX_MOMENTS / MEMORY_WALK_MAX_SINGLES, are injected when
     MEMORY_WALK_INJECTION_ENABLED, else logged as held. Nothing clearing
     the share is below_floor — a real refusal, since the share always exists.

Delivery is STITCHED INTO THE MEMORY INSERTION. get_context appends the
block to session_context["relevant_memories"], the string recall left there
and the engine prefixes to the user message on every turn path, and returns
None — recall's own contract. The model gets one delivery with two labelled
parts: what matched, then what was around it. The ContextBlock is still
built (build_for_seeds returns it) so the dev page can show the verbatim
text beside recall's.

Injected members are marked accessed (VectorStore.mark_accessed) because
curiosity and the bridge manager read access counts as "was it read", and
these were. Logged-only ones are not, and the simulator marks nothing.
"""

from typing import Any, Dict, List, Optional, Tuple

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from core.logger import log_info
from core.temporal import format_calendar_date


class WalkContextSource(ContextSource):
    """Injects up to MEMORY_WALK_MAX_MOMENTS moments (plus a couple of dated
    singles) as a clearly framed block, or nothing. Logs every turn it ran on."""

    @property
    def source_name(self) -> str:
        return "memory_walk"

    @property
    def priority(self) -> int:
        return SourcePriority.MEMORY_WALK

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        if session_context.get("is_pulse"):
            return None
        seeds = session_context.get("recall_seeds")
        if not seeds:
            return None

        block, _trace = self.build_for_seeds(seeds, user_input, log=True)
        if block is None:
            return None
        # Stitched into the memory insertion, not delivered as its own block:
        # recall left <relevant_memories> in session_context (it runs first,
        # priority 50), and the engine prefixes that one string to the user
        # message on every turn path. Appending here means the model gets one
        # delivery with two labelled parts — what matched, then what was
        # around it — instead of recall at the top of the message and the
        # walk at the bottom of the live context. Same front door as recall.
        existing = session_context.get("relevant_memories") or ""
        session_context["relevant_memories"] = (
            f"{existing}\n\n{block.content}" if existing else block.content)
        meta = session_context.setdefault("relevant_memories_metadata", {})
        meta["walk_moments"] = block.metadata.get("moment_count", 0)
        meta["walk_singles"] = block.metadata.get("single_count", 0)
        return None

    def build_for_seeds(self, seeds: List[tuple], user_input: str,
                        log: bool = True,
                        floor: Optional[float] = None,
                        deliver: Optional[bool] = None,
                        alpha: Optional[float] = None,
                        lambdas: Optional[Dict[str, float]] = None,
                        seed_mode: Optional[str] = None,
                        exclude_seed_moments: Optional[bool] = None,
                        max_moments: Optional[int] = None,
                        members_per_moment: Optional[int] = None,
                        max_singles: Optional[int] = None):
        """Run walk -> rank moments -> gate -> format for one seed set.

        Returns (block_or_None, trace). The trace holds the outcome, the
        moments and singles as dicts (with sentences and dates resolved),
        the seed moments (what recall found, grouped the same way, for a
        side-by-side), the ids injected, and the parameters the walk ran
        under — what the log stores and what an inspection surface shows.
        `log=False` runs the same path without writing a row or marking
        anything accessed, so looking at the feature never looks later like
        the feature having fired. Every keyword after `log` overrides its
        config value for this one call (`floor` is a share of the walk, the
        MEMORY_WALK_MOMENT_MIN_SHARE bar); production passes none of them.
        """
        import config
        from engine import memory_graph
        from engine import walk_log

        if floor is None:
            floor = config.MEMORY_WALK_MOMENT_MIN_SHARE
        if deliver is None:
            deliver = config.MEMORY_WALK_INJECTION_ENABLED
        if exclude_seed_moments is None:
            exclude_seed_moments = config.MEMORY_WALK_EXCLUDE_SEED_MOMENTS
        max_moments = config.MEMORY_WALK_MAX_MOMENTS if max_moments is None else max(0, int(max_moments))
        members_per_moment = (config.MEMORY_WALK_MEMBERS_PER_MOMENT if members_per_moment is None
                              else max(1, int(members_per_moment)))
        max_singles = config.MEMORY_WALK_MAX_SINGLES if max_singles is None else max(0, int(max_singles))

        trace: Dict[str, Any] = {
            "outcome": None, "moments": [], "singles": [], "seed_moments": [],
            "injected_ids": [], "seed_count": len(seeds), "seeds_in_graph": 0,
            "moments_reached": None, "seed_moment_share": None,
            "floor": floor,
            "params": {
                "alpha": None, "lambdas": None, "seed_mode": None,
                "exclude_seed_moments": bool(exclude_seed_moments),
                "max_moments": max_moments, "members_per_moment": members_per_moment,
                "max_singles": max_singles,
            },
        }

        def _record(**extra):
            if not log:
                return
            walk_log.record_walk(
                outcome=trace["outcome"],
                prompt=user_input,
                seed_count=trace["seed_count"],
                seeds_in_graph=trace["seeds_in_graph"],
                candidates={
                    "moments": trace["moments"], "singles": trace["singles"],
                    "seed_moments": trace["seed_moments"], "params": trace["params"],
                },
                floor=trace["floor"],
                injected_count=len(trace["injected_ids"]),
                moments_reached=trace["moments_reached"],
                seed_moment_share=trace["seed_moment_share"],
                **extra,
            )

        graph = memory_graph.ensure_graph()
        if graph is None:
            trace["outcome"] = "no_graph"
            _record()
            return None, trace

        graph_meta = {
            "graph_built_at": graph.built_at.isoformat(),
            "graph_size": graph.size,
        }

        result = memory_graph.walk(graph, seeds, alpha=alpha, lambdas=lambdas,
                                   seed_mode=seed_mode)
        trace["params"].update({
            "alpha": result.alpha, "lambdas": result.lambdas,
            "seed_mode": result.seed_mode,
        })
        trace["seeds_in_graph"] = result.seeds_in_graph
        trace["missing_seed_ids"] = result.missing_seed_ids
        if result.seeds_in_graph == 0:
            trace["outcome"] = "no_seeds_in_graph"
            _record(**graph_meta)
            return None, trace

        seed_batches = memory_graph.seed_batches_of(result)
        ranking = memory_graph.rank_moments(
            result,
            exclude_batches=seed_batches if exclude_seed_moments else (),
            top_n=config.MEMORY_WALK_LOG_MOMENTS,
            members_per_moment=members_per_moment,
            top_singles=config.MEMORY_WALK_LOG_CANDIDATES,
            min_share=floor,
        )
        total = ranking.total_nonseed_mass or 1.0
        trace["moments_reached"] = ranking.moments_reached
        trace["seed_moment_share"] = ranking.seed_batch_share
        trace["params"]["moments_touched"] = ranking.moments_touched
        trace["params"]["moment_min_share"] = floor

        # Sentences and dates for every batch in play, one query.
        sentences = self._sentences_for(
            [m.batch_id for m in ranking.moments] + list(seed_batches))

        seed_ids = [int(memory_id) for memory_id, _ in seeds]
        trace["seed_moments"] = self._seed_moments(graph, seed_ids, seed_batches, sentences)
        trace["moments"] = [
            dict(m.as_dict(), **self._header(m.batch_id, sentences))
            for m in ranking.moments
        ]
        trace["singles"] = [dict(c.as_dict(), relative=round(c.mass / total, 4))
                            for c in ranking.singles]

        if not ranking.moments and not ranking.singles:
            trace["outcome"] = "empty"
            _record(**graph_meta)
            return None, trace

        # Eligibility is the share of the walk, the same bar as "reached".
        eligible_moments = [m for m in ranking.moments if m.relative >= floor][:max_moments]
        eligible_singles = [c for c in ranking.singles if c.mass / total >= floor][:max_singles]

        def _flag(which: str, chosen, key="eligible"):
            ids = {id(x) for x in chosen}
            for entry, obj in zip(trace[which],
                                  ranking.moments if which == "moments" else ranking.singles):
                entry[key] = id(obj) in ids

        _flag("moments", eligible_moments)
        _flag("singles", eligible_singles)

        if not eligible_moments and not eligible_singles:
            trace["outcome"] = "below_floor"
            _record(**graph_meta)
            return None, trace

        if not deliver:
            trace["outcome"] = "held"
            _record(**graph_meta)
            return None, trace

        # Resolve text now, not earlier: an id the store no longer holds
        # (deleted since the build) simply drops out.
        from memory.vector_store import get_vector_store
        store = get_vector_store()
        resolved_moments: List[Tuple[Any, Dict[str, Any], List[Any]]] = []
        for m in eligible_moments:
            members = [mem for mem in (store.get_memory(c.memory_id) for c in m.members)
                       if mem is not None]
            if members:
                resolved_moments.append((m, self._header(m.batch_id, sentences), members))
        resolved_singles = [(c, mem) for c in eligible_singles
                            for mem in [store.get_memory(c.memory_id)] if mem is not None]

        injected_ids = [mem.id for _, _, members in resolved_moments for mem in members]
        injected_ids += [mem.id for _, mem in resolved_singles]
        if not injected_ids:
            trace["outcome"] = "empty"
            _record(**graph_meta)
            return None, trace

        injected_batches = {m.batch_id for m, _, _ in resolved_moments}
        for entry in trace["moments"]:
            entry["injected"] = entry["batch_id"] in injected_batches
        injected_single_ids = {mem.id for _, mem in resolved_singles}
        for entry in trace["singles"]:
            entry["injected"] = entry["id"] in injected_single_ids

        trace["outcome"] = "injected"
        trace["injected_ids"] = injected_ids
        _record(**graph_meta)

        # Access is a production side effect: an inspection run that does
        # not log must not mark anything read either.
        if log:
            try:
                store.mark_accessed(injected_ids)
            except Exception as e:
                log_info(f"Memory walk: access mark skipped ({e})", prefix="🕸️")
            log_info(
                "Memory walk: injecting " + ", ".join(
                    [f"moment {m.batch_id[:8]} ({len(members)}) {m.mass:.4f}"
                     for m, _, members in resolved_moments]
                    + [f"#{mem.id} [{c.route}] {c.mass:.4f}" for c, mem in resolved_singles]
                ),
                prefix="🕸️",
            )
        return self._format(resolved_moments, resolved_singles), trace

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _sentences_for(batch_ids) -> Dict[str, Dict[str, Any]]:
        """batch_id -> {sequence, content, created_at}; {} on any trouble, so
        a narrative hiccup costs a header, never the block."""
        try:
            from memory.narrative_store import get_narrative_store
            return get_narrative_store().get_entries_by_batch_ids(batch_ids)
        except Exception as e:
            log_info(f"Memory walk: narrative lookup skipped ({e})", prefix="🕸️")
            return {}

    @staticmethod
    def _header(batch_id: str, sentences: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        entry = sentences.get(batch_id) or {}
        return {
            "sentence": entry.get("content"),
            "date": format_calendar_date(entry.get("created_at")),
            "created_at": entry.get("created_at"),
        }

    def _seed_moments(self, graph, seed_ids: List[int], seed_batches: List[str],
                      sentences: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """What recall found, grouped as moments — the left half of the
        side-by-side. Seeds with no batch are listed under batch_id None."""
        by_batch: Dict[Optional[str], List[int]] = {}
        for sid in seed_ids:
            by_batch.setdefault(graph.batch_of(sid), []).append(sid)
        out = []
        for batch_id in seed_batches:
            out.append(dict(
                {"batch_id": batch_id, "sequence": graph.batch_sequence.get(batch_id),
                 "seed_ids": by_batch.get(batch_id, []),
                 "size": int(graph.members_of(batch_id).shape[0])},
                **self._header(batch_id, sentences)))
        if by_batch.get(None):
            out.append({"batch_id": None, "sequence": None, "seed_ids": by_batch[None],
                        "size": 0, "sentence": None, "date": "", "created_at": None})
        return out

    def _format(self, moments, singles) -> ContextBlock:
        # Time order: a moment sorts itself. Mass decided which moments
        # made the cut; it has no say in where they sit.
        moments = sorted(moments, key=lambda t: (
            t[0].sequence if t[0].sequence is not None else 1 << 30, t[0].batch_id))
        lines = [
            "<nearby_moments>",
            "Around the memories above: other stretches of conversation your "
            "memory has been near, reached by walking its own structure rather "
            "than retrieved in answer to anything — the stretch before or after "
            "something recalled, or a stretch in which something like it was "
            "said. They are here to set the stage, the messy lived context of the "
            "relevant times, and may or may not be directly useful. Each is headed "
            "by the one-line account written for that stretch at the time, with "
            "its date, and followed by the memories from it the walk reached. A "
            "stretch is ten turns of conversation, not a topic, so a heading may "
            "mention a thread this turn is not about. Proximity is NOT relevance: "
            "no connection to what was actually asked has been established, and "
            "no connection between these moments is implied either. Use one only "
            "if it genuinely bears on the turn. Ignoring all of it costs nothing, "
            "and stretching to connect one costs a great deal.",
        ]
        for moment, header, members in moments:
            date = header.get("date") or ""
            sentence = header.get("sentence") or "(no account was written for this stretch)"
            lines.append(f"[{date + ' — ' if date else ''}{sentence}]")
            for mem in members:
                lines.append(f"  - {mem.content}")
        if singles:
            lines.append("Alone, with no stretch to belong to:")
            for cand, mem in singles:
                # content_changed_at, as on recall's lines above: when the
                # memory was recorded or last revised, not when it was last
                # repeated.
                date = format_calendar_date(mem.content_changed_at)
                lines.append(f"- [{cand.route}] {mem.content}" + (f" ({date})" if date else ""))
        lines.append("</nearby_moments>")

        return ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            metadata={
                "memory_ids": [mem.id for _, _, members in moments for mem in members]
                              + [mem.id for _, mem in singles],
                "batch_ids": [m.batch_id for m, _, _ in moments],
                "moment_count": len(moments),
                "single_count": len(singles),
            },
            # Never delivered as a block: get_context stitches the content
            # onto recall's string. The placement is recorded for the record
            # (the user message, like recall's block) and for the dev page.
            placement="live_message",
        )
