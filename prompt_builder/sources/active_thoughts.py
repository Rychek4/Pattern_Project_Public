"""
Pattern Project - Active Thoughts Context Source
Injects the AI's working memory (active thoughts) into prompts
"""

from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock
from core.logger import log_info


# Priority for active thoughts: after core memory (10), before intentions (22)
# This is "who I'm being right now" - more foundational than tasks
ACTIVE_THOUGHTS_PRIORITY = 18


class ActiveThoughtsSource(ContextSource):
    """
    Provides the AI's active thoughts - its working memory.

    This is the AI's private "stream of consciousness" that persists
    across sessions. Unlike memories (which decay) or intentions
    (which have triggers), active thoughts persist until explicitly changed.

    The AI has complete control over this list - it can add, edit,
    rerank, or delete thoughts at any time using the set_active_thoughts tool.

    Maximum 5 items stored, and ALL of them are displayed in every prompt.
    A pin the AI can't see isn't on the wall — the cap is what keeps full
    visibility affordable, and full visibility is what makes the replace-all
    set_active_thoughts tool safe (a rewrite is always fully informed).
    """

    @property
    def source_name(self) -> str:
        return "active_thoughts"

    @property
    def priority(self) -> int:
        return ACTIVE_THOUGHTS_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Get active thoughts for prompt injection."""
        from agency.active_thoughts import get_active_thoughts_manager

        try:
            manager = get_active_thoughts_manager()
            thoughts = manager.get_all()

            # Check if this is a pulse trigger
            is_pulse = session_context.get("is_pulse", False)

            if not thoughts:
                content = self._build_pulse_empty_context() if is_pulse else self._build_empty_context()
            elif is_pulse:
                content = self._build_pulse_context(thoughts)
            else:
                content = self._build_context(thoughts)

            # Store count in session context for other sources
            session_context["active_thoughts_count"] = len(thoughts)

            return ContextBlock(
                source_name=self.source_name,
                content=content,
                priority=self.priority,
                include_always=True,
                metadata={
                    "thought_count": len(thoughts),
                    "displayed_count": len(thoughts),
                    "is_pulse": is_pulse,
                    "thoughts": [
                        {"rank": t.rank, "slug": t.slug, "topic": t.topic}
                        for t in thoughts
                    ]
                }
            )

        except Exception as e:
            log_info(f"ActiveThoughtsSource error: {e}")
            return None

    def _build_empty_context(self) -> str:
        """Build context when there are no active thoughts."""
        return "<active_working_memory>Empty. Use the set_active_thoughts tool to add thoughts.</active_working_memory>"

    def _build_context(self, thoughts) -> str:
        """Build context with all active thoughts."""
        total_count = len(thoughts)

        # Build project name lookup for thoughts with project_id
        project_names = self._get_project_names(thoughts)
        path_notes = self._get_path_annotations(thoughts)

        lines = [
            "<active_working_memory>",
            f"Your active thoughts ({total_count} of 5 max):",
            "",
        ]

        for thought in thoughts:
            header = f"{thought.rank}. [{thought.slug}] {thought.topic}"
            if thought.project_id and thought.project_id in project_names:
                header += f" (project: {project_names[thought.project_id]})"
            lines.append(header)
            # Indent elaboration and wrap in quotes for clarity
            elaboration_lines = thought.elaboration.split('\n')
            for i, line in enumerate(elaboration_lines):
                if i == 0:
                    lines.append(f'   "{line}')
                else:
                    lines.append(f'   {line}')
            # Close quote on last line
            if elaboration_lines:
                lines[-1] = lines[-1] + '"'
            lines.extend(self._thought_path_lines(thought, path_notes))
            lines.append("")

        lines.extend([
            "You control this completely. Update anytime using the set_active_thoughts tool.",
            "",
            "Keep it focused (~50-75 words per elaboration). This is your compass",
            "for interacting with reality, not a place for extended prose.",
            "</active_working_memory>",
        ])

        return "\n".join(lines)

    def _build_pulse_empty_context(self) -> str:
        """Build pulse context when there are no active thoughts."""
        return "\n".join([
            "<active_working_memory_pulse>",
            "The pulse has fired — a moment for reflection.",
            "",
            "You have no active thoughts. Your compass is empty.",
            "What is on your mind? What matters to you right now?",
            "",
            "Use the set_active_thoughts tool to define your working memory.",
            "</active_working_memory_pulse>",
        ])

    def _build_pulse_context(self, thoughts) -> str:
        """Build pulse-specific context showing all thoughts with reflective prompts."""
        total_count = len(thoughts)

        # Build project name lookup for thoughts with project_id
        project_names = self._get_project_names(thoughts)
        path_notes = self._get_path_annotations(thoughts)

        lines = [
            "<active_working_memory_pulse>",
            "The pulse has fired — a moment for reflection.",
            "",
            f"Your active thoughts (all {total_count}):",
            "",
        ]

        for thought in thoughts:
            header = f"{thought.rank}. [{thought.slug}] {thought.topic}"
            if thought.project_id and thought.project_id in project_names:
                header += f" (project: {project_names[thought.project_id]})"
            lines.append(header)
            elaboration_lines = thought.elaboration.split('\n')
            for i, line in enumerate(elaboration_lines):
                if i == 0:
                    lines.append(f'   "{line}')
                else:
                    lines.append(f'   {line}')
            if elaboration_lines:
                lines[-1] = lines[-1] + '"'
            lines.extend(self._thought_path_lines(thought, path_notes))
            lines.append("")

        lines.extend([
            "These thoughts are your compass. Ask yourself:",
            "- Do these still reflect what matters to you right now?",
            "- Is there something you've been thinking about that isn't captured here?",
            "- Are any of these stale or resolved?",
            "",
            "Update using the set_active_thoughts tool if anything has shifted.",
            "</active_working_memory_pulse>",
        ])

        return "\n".join(lines)

    @staticmethod
    def _get_path_annotations(thoughts) -> Dict[str, str]:
        """Staleness annotation per linked path, from the touch log.

        Document provenance: a link is a signal, not just a string —
        "last edited 12 days ago" tells the reader whether the file is alive
        or dusty, and "missing from disk" flags a dangling link. Touch
        metadata
        only, and a touch is itself a lived event — ambient-safe under Rule 1
        (memory/document_registry.py).
        Best-effort: on any trouble, paths render bare.
        """
        all_paths = [p for t in thoughts for p in (t.paths or [])]
        if not all_paths:
            return {}
        notes: Dict[str, str] = {}
        # Both halves log rather than pass silently: a persistent failure
        # here degrades every linked path to a bare string, which reads
        # exactly like "this file has no history" — the wrong signal.
        try:
            from core.temporal import format_fuzzy_relative_time
            from memory.document_registry import get_document_registry
            last = get_document_registry().get_last_touches(all_paths)
            for path in all_paths:
                if path in last:
                    kind, when = last[path]
                    notes[path] = f"{kind} {format_fuzzy_relative_time(when)}"
        except Exception as e:
            log_info(f"Thought-link staleness unavailable: {e}")
        try:
            from pathlib import Path
            import config
            storage = Path(config.FILE_STORAGE_DIR)
            for path in all_paths:
                if path not in notes and not (storage / path).exists():
                    notes[path] = "missing from disk — not created yet, or moved outside the tools"
        except Exception as e:
            log_info(f"Thought-link existence check unavailable: {e}")
        return notes

    @staticmethod
    def _thought_path_lines(thought, path_notes: Dict[str, str]) -> list:
        """Render one thought's linked files beneath its elaboration."""
        lines = []
        for path in (thought.paths or []):
            note = path_notes.get(path)
            lines.append(f"   ↳ file: {path}" + (f" ({note})" if note else ""))
        return lines

    def _get_project_names(self, thoughts) -> Dict[int, str]:
        """Look up project names for thoughts that have project_id set."""
        project_ids = {t.project_id for t in thoughts if t.project_id}
        if not project_ids:
            return {}

        try:
            from agency.projects import get_project_manager
            manager = get_project_manager()
            names = {}
            for pid in project_ids:
                project = manager.get(pid)
                if project:
                    names[pid] = project.name
            return names
        except Exception:
            return {}


# Global instance
_active_thoughts_source: Optional[ActiveThoughtsSource] = None


def get_active_thoughts_source() -> ActiveThoughtsSource:
    """Get the global ActiveThoughtsSource instance."""
    global _active_thoughts_source
    if _active_thoughts_source is None:
        _active_thoughts_source = ActiveThoughtsSource()
    return _active_thoughts_source
