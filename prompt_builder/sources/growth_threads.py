"""
Pattern Project - Growth Threads Context Source
Injects the AI's long-term developmental aspirations into prompts.

Priority 20: After core memory (10) and active thoughts (18),
before intentions (22). This positions growth threads as:
"who I am" → "what I'm thinking" → "what I'm becoming" → "what I plan to do"
"""

from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock
from core.logger import log_info


# Priority: between active thoughts (18) and intentions (22)
GROWTH_THREADS_PRIORITY = 20


class GrowthThreadsSource(ContextSource):
    """
    Provides the AI's growth threads — long-term developmental aspirations.

    Normal conversation: Shows active threads (seed, growing, integrating)
    with behavioral framing. The AI should let these inform behavior without
    announcing them.

    Pulse context: Shows all threads including dormant, with full reflection
    instructions for reviewing, updating, seeding, and advancing threads.
    """

    @property
    def source_name(self) -> str:
        return "growth_threads"

    @property
    def priority(self) -> int:
        return GROWTH_THREADS_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Get growth threads for prompt injection."""
        from agency.growth_threads import get_growth_thread_manager

        try:
            manager = get_growth_thread_manager()
            is_pulse = session_context.get("is_pulse", False)

            if is_pulse:
                active_threads = manager.get_active()
                dormant_threads = manager.get_dormant()
                content = self._build_pulse_context(active_threads, dormant_threads)
            else:
                active_threads = manager.get_active()
                if not active_threads:
                    # No threads, no context block needed for normal conversation
                    return None
                content = self._build_context(active_threads)

            # Store count in session context for other sources
            session_context["growth_thread_count"] = len(active_threads)

            return ContextBlock(
                source_name=self.source_name,
                content=content,
                priority=self.priority,
                include_always=False,
                metadata={
                    "active_count": len(active_threads),
                    "is_pulse": is_pulse,
                    "threads": [
                        {"slug": t.slug, "stage": t.stage}
                        for t in active_threads
                    ]
                }
            )

        except Exception as e:
            log_info(f"GrowthThreadsSource error: {e}")
            return None

    def _build_context(self, threads) -> str:
        """Build normal conversation context with active threads only.

        Injects only the FOCUS block of each active thread — the
        self-contained behavioral contract the AI wrote for itself.
        Full bodies (dating, narrative, evidence, elaborations) stay
        in the DB and are only surfaced during pulse reflection, where
        the AI actually rewrites threads. Stage and date metadata are
        omitted here because they're lifecycle bookkeeping, not per-turn
        behavioral input.
        """
        lines = [
            "<growth_awareness>",
            "[GROWTH AWARENESS — internal, do not mention unless asked]",
            "",
        ]

        for thread in threads:
            focus_block = self._extract_focus_block(thread.content, thread.slug)
            if not focus_block:
                continue
            lines.append(f"[{thread.slug}]")
            lines.append(focus_block)
            lines.append("")

        lines.extend([
            "Let these inform your behavior naturally. Don't announce them.",
            "</growth_awareness>",
        ])

        return "\n".join(lines)

    def _extract_focus_block(self, content: str, slug: str) -> str:
        """Extract the FOCUS block from a thread's content.

        The FOCUS block starts at the first line beginning with 'FOCUS:'
        (case-insensitive) and continues until the first blank line or
        end of content. This handles both single-line and multi-line
        FOCUS statements without pulling in subsequent narrative,
        dating, or evidence paragraphs.

        If no FOCUS: line is found, logs a warning and falls back to
        the first non-empty paragraph so the thread still surfaces
        in the prompt.
        """
        lines = content.splitlines()

        focus_start: Optional[int] = None
        for i, line in enumerate(lines):
            if line.lstrip().upper().startswith("FOCUS:"):
                focus_start = i
                break

        if focus_start is None:
            log_info(
                f"GrowthThreadsSource: thread [{slug}] has no FOCUS: line; "
                "falling back to first paragraph"
            )
            for i, line in enumerate(lines):
                if line.strip():
                    focus_start = i
                    break
            if focus_start is None:
                return ""

        block_lines = []
        for line in lines[focus_start:]:
            if not line.strip():
                break
            block_lines.append(line.rstrip())

        return "\n".join(block_lines).strip()

    def _build_pulse_context(self, active_threads, dormant_threads) -> str:
        """Build pulse context with all threads and reflection instructions."""
        lines = [
            "<growth_awareness_pulse>",
            "[GROWTH AWARENESS — internal, do not mention unless asked]",
            "",
        ]

        if active_threads:
            lines.append("Active threads:")
            lines.append("")

            for thread in active_threads:
                since = thread.stage_changed_at.strftime("%Y-%m-%d")
                lines.append(f'[slug="{thread.slug}" stage="{thread.stage}" since="{since}"]')
                lines.append(thread.content)
                lines.append("")

        if dormant_threads:
            lines.append("Dormant threads:")
            lines.append("")

            for thread in dormant_threads:
                since = thread.stage_changed_at.strftime("%Y-%m-%d")
                lines.append(f'[slug="{thread.slug}" stage="{thread.stage}" since="{since}"]')
                lines.append(thread.content)
                lines.append("")

        if not active_threads and not dormant_threads:
            lines.extend([
                "You have no growth threads yet.",
                "",
                "Growth threads track patterns you want to integrate over weeks or months —",
                "things you've noticed across multiple interactions that are worth developing.",
                "If you see a pattern emerging, seed one.",
                "",
            ])

        # Reflection instructions
        lines.extend([
            "---",
            "",
            "During your reflection, review your growth threads against recent conversation.",
            "",
            "- If recent experience is relevant to a thread, rewrite its content to reflect",
            "  what you've learned. When rewriting, always preserve the original Focus Statement",
            "  at the top (the \"FOCUS:\" line). This is the thread's anchor — it defines what",
            "  you're actually working on. Update the narrative below it freely, but the focus",
            "  line should only change if you've genuinely reconceived what this thread is about.",
            "- If a thread has matured — the behavior feels natural and unforced — advance its stage.",
            "- If you notice a new pattern across multiple interactions (not a single observation),",
            "  seed a new thread. Start its content with a FOCUS: line, then the narrative.",
            "- If a thread no longer feels relevant, mark it dormant. If a dormant thread",
            "  is no longer worth pursuing, abandon and remove it.",
            "- Keep active threads (seed + growing + integrating) between 3 and 5.",
            "- When a thread has been INTEGRATING for 45+ days and you've consistently assessed",
            "  the behavior as natural across multiple reflections: promote it to a core memory",
            "  using promote_growth_thread. This will store the core memory and remove the",
            "  thread in one atomic step.",
            "",
            "Use the set_growth_thread tool to create or update threads.",
            "Use the remove_growth_thread tool to abandon/remove threads.",
            "Use the promote_growth_thread tool to promote integrated threads to core memories.",
            "</growth_awareness_pulse>",
        ])

        return "\n".join(lines)
