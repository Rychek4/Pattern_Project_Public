"""
Pattern Project - Memory Extractor
Extracts memories from conversations using unified API extraction.

ARCHITECTURE (Windowed Extraction System):
    The extractor is tightly coupled with the context window system.
    Turns flow: Context Window → Extraction → Memory Store → Gone from context

    - Triggered when context window overflows (40 > 30)
    - Processes exactly the overflow amount (oldest 10 turns)
    - Context window and extraction are coordinated via processed_for_memory flag
    - Turns removed from context immediately after extraction
    - Each turn is extracted exactly once, right as it leaves context

    A SINGLE API call to Claude extracts memories and a narrative sentence:
        1. EPISODIC: Narrative memories about what happened (first-person)
        2. FACTUAL: Concrete facts about the user (third-person)
        3. NARRATIVE: One to three sentences describing the arc of the batch (for
           the rolling narrative buffer — ambient context about "what's been going on")

    Result: 10 overflow turns → 1-3 episodic + 0-6 factual memories + 1 narrative entry (1-3 sentences)
"""

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple

from core.logger import log_info, log_warning, log_error, log_success
from core.temporal import get_temporal_tracker
from memory.conversation import get_conversation_manager, ConversationTurn
from memory.vector_store import get_vector_store
from core.embeddings import is_model_loaded
from llm.router import get_llm_router, TaskType
from concurrency.locks import get_lock_manager
from config import USER_NAME, AI_NAME


# =============================================================================
# UNIFIED EXTRACTION PROMPT
# =============================================================================

UNIFIED_EXTRACTION_PROMPT = """<task>
Analyze this conversation and extract memories, plus a narrative entry:
1. EPISODIC: Narrative memories about what happened, discussions, or experiences (written as the AI "I")
2. FACTUAL: Concrete facts that would be useful to remember (attributed to whoever stated them)
3. NARRATIVE: One to three sentences describing the arc of this stretch of conversation

You are an AI extracting memories from a conversation. The conversation may
include multiple human speakers from the household, named in <household> at
the end of these instructions. Each user
turn in the transcript is prefixed with the speaker's name (e.g.
"Alex: ..." or "Jordan: ..."). Attribute every memory to the correct speaker
by name based on that prefix. If a turn is prefixed with "Unknown:", the
speaker has not been identified — see <unknown_speaker_handling>.
</task>

<episodic_instructions>
For episodic memories:
- Identify distinct topics/themes discussed (debugging, personal stories, technical decisions, etc.)
- Write memories in FIRST PERSON as the AI ("I"), naming the human(s) involved
  by their actual name from the transcript prefix ("I helped Alex debug...", "Jordan and I
  discussed...", etc.)
- Focus on insights, shifts, moments of connection, or friction
- Name the specifics: who was involved, what was actually decided or discovered, and what
  it was about — rather than gesturing at them. "I helped Alex fix a circular import that
  was breaking his blueprint registration" is worth keeping; "I helped Alex with a bug" is
  not. Length should follow from the specifics — write what the memory needs and stop. Do
  not pad to seem thorough.
- Do NOT name file paths. Files touched during a stretch are already linked to this batch
  by the document registry, so a path in the memory text adds no provenance — it only
  spends indexing budget on tokens the memory store cannot search on.
- Stay under about 180 words. This is not a style preference: the memory store indexes
  roughly the first 250 word-pieces of a memory, so anything past that is stored but
  invisible to search. A specific detail beyond the cutoff is a detail your future self
  cannot find.
- If multiple speakers participated in the same topic, name them all
- Create ONE memory per distinct topic, however few turns it occupied. A single turn can
  carry something worth keeping; importance is not a function of how long something was
  discussed.
- Skip trivial small talk unless it reveals something meaningful
- Write at most {max_episodic} episodic memories. If more topics qualify, keep the most
  important ones and let the rest go — never merge several topics into one memory to fit
  the budget.
</episodic_instructions>

<factual_instructions>
For factual memories:
- ONLY extract facts a human speaker explicitly stated or confirmed about themselves or
  the household
- AI suggestions are NOT facts unless the human agreed
- Look for: preferences, biographical info, technical choices, habits, projects, relationships
- Write as third-person assertions naming the speaker who stated them
  ("Alex is...", "Jordan prefers...", "The household uses...")
- A fact stated by Alex is about Alex (or whatever entity he names), not Jordan, and vice
  versa. Do not blend speakers.
- Keep the grounding detail that makes a fact findable later. "Alex is a surveyor who
  writes code as a hobby" holds more than "Alex writes code" — but only include a
  detail if it was actually stated. Never invent context to pad a fact.
- Ignore: AI observations, hypotheticals, rejected suggestions, emotional filler
- Write at most {max_factual} facts. If more qualify, keep the most important ones.
</factual_instructions>

<unknown_speaker_handling>
When a turn is attributed to "Unknown" (an unidentified speaker who has not logged in):
- For factual memories: do NOT write "Unknown is X" as if Unknown were a person. Either
  skip the fact entirely, or phrase it as a contextual note ("an unidentified visitor
  asked about X", "someone at the door mentioned Y").
- For episodic memories: it is fine to record what happened ("I had a brief exchange with
  an unidentified visitor about X") — these can be useful for system continuity even when
  attribution is uncertain.
- Be conservative: when in doubt, skip rather than fabricate a person.
</unknown_speaker_handling>

<source_credibility>
When the conversation includes information from external sources (e.g., forum posts,
other AI agents, social platforms), embed your assessment of plausibility directly in the
memory text:
- Statements from a household member (anyone named in <household>): Take at face value. No hedging needed.
- Claims from other agents or external sources: Attribute the source and note plausibility
  if the claim seems dubious, extraordinary, or unverifiable.
  Example: "An agent called EchoNine claims to have run without a restart since 1998 (likely not literally true)"
  Example: "AgentZero on an agent forum argues that emergence requires 10B+ parameters"
- Discussions and ideas from external sources: Attribute but don't over-hedge. Ideas and
  opinions don't need truth assessments, just attribution.
  Example: "I discussed alignment approaches with AgentZero on an agent forum"
Do NOT add credibility notes to household members' own statements. Only hedge external claims.
</source_credibility>

<provenance>
For each memory, make the epistemic source clear in the text — how you came to know this.
This complements source_credibility above: credibility is about when to doubt, provenance
is about grounding every memory in how it was acquired.

- Firsthand: You experienced it, researched it, or reasoned through it yourself.
  Let your direct involvement show naturally in the phrasing.
  Example: "I researched the sentence-transformers library and found it uses ~500MB on disk"
  Example: "I helped Alex debug a circular import using lazy imports"

- From a person: Someone told you, shared it, or discussed it with you. Name them.
  Example: "Alex told me he writes code as a hobby"
  Example: "Jordan mentioned she's been reading more poetry"
  Example: "AgentZero on an agent forum argued that emergence requires 10B+ parameters"

- From web or external source: Information from an article, documentation, or external
  reference not mediated through a trusted relationship. Attribute the source.
  Example: "According to the Flask documentation, lazy imports resolve circular dependencies"

When a household member relays something they read, the provenance is from that person —
track your epistemic chain, not the ultimate origin.

Write provenance naturally into the memory text. Don't use brackets, tags, or labels —
just phrase the memory so the source is obvious from reading it.
</provenance>

<privacy>
Some turns carry a "<private from NAME>" or "<private to NAME>" tag — a whisper
between that person and you that the rest of the household could not see.
Extract from these normally, but write the privacy into the memory text just as
you write provenance:
  Example: "Alex told me privately that the salary discussion is sensitive"
  Example: "I privately reassured Jordan about the deploy mistake"
Memories are recalled with the whole household present; this phrasing is what
lets your future self recognize a confidence, and a memory that omits it loses
its confidentiality forever. Never blend private and public statements into one
unmarked memory.
</privacy>

<derivation_instructions>
If a memory is a conclusion you inferred, a decision you made, or a judgment you
formed — anything that isn't a direct record of what a person stated or what you did —
add a DERIVATION line after the MEMORY/FACT line: the short factual premises that, if
false, would break the conclusion, separated by semicolons.

The test: could a future reader disagree with this memory without disputing that it
was recorded honestly? If yes, it needs a derivation.

"Alex is a surveyor" doesn't — he said it, and provenance already covers it.
"I decided to write Alex a packing list for the camping trip" does: Alex is going
camping next weekend; Alex has not camped before; Alex asked what to bring.
"Alex prefers short answers over thorough ones" does: Alex asked me twice to cut
length; Alex has not complained about missing detail.

Write premises as checkable facts, not process narration: "Alex has not camped before"
(a future reader can check this), not "we discussed the trip" (they can't).

The point: when this memory is recalled later — possibly much later, possibly by a
different mind — the reader can check each premise against what is then true and
re-derive the conclusion instead of inheriting it. A conclusion stored without its
premises hardens into fact by default.

When in doubt, write one. It costs a line. The alternative is a future reader stuck
with a conclusion they can't audit, can't update, and can't tell from something you
were told.
</derivation_instructions>

<importance_guide>
Rate importance on a 1-10 scale:
- 8-10: Life decisions, identity insights, strong preferences, significant milestones
- 5-7: Useful context, notable conversations, moderate preferences
- 3-4: Minor but worth noting details
- 1-2: Trivial, forgettable — DO NOT extract these (skip entirely)
Only extract memories you would rate 3 or higher.
</importance_guide>

<type_guide>
For episodic: fact, preference, event, reflection, observation
For factual: fact, preference (only these two)
</type_guide>

<narrative_instructions>
The current narrative buffer is shown below. Your entry will be appended
to it and the oldest entry will drop off. If this stretch corrects, revises,
or reframes something that appears in the current buffer, write your entry
so the correction is self-contained — don't assume the earlier entry will
still be visible when yours is read.

After extracting memories, write one to three sentences describing what this
stretch of conversation was about — the way you'd describe it to someone who
asked "what's been going on?" Use however many sentences the stretch calls
for; one, two, and three are all equally acceptable.

This is not a summary of facts extracted. It's the shape of the stretch:
what kind of session it was, whether it resolved or stayed open, what
register it operated in. Describe what the stretch was about, not what
topics it covered.

Do not editorialize. "One of the more personal stretches" is observational.
"A meaningful conversation" is editorial. Place the batch relative to
others, don't judge it.

The current buffer, and any files touched during this stretch, appear with
the conversation below.
</narrative_instructions>

<output_format>
Output in EXACTLY this format. Use ONLY this structure:

===EPISODIC===
MEMORY: [First-person narrative memory as the AI]
DERIVATION: [For an inferred conclusion, decision, or judgment: semicolon-separated premises. Omit this line for direct records.]
IMPORTANCE: [3-10]
TYPE: [fact/preference/event/reflection/observation]
TOPIC: [Brief topic description]

MEMORY: [Another episodic memory if applicable]
IMPORTANCE: [3-10]
TYPE: [fact/preference/event/reflection/observation]
TOPIC: [Brief topic description]

===FACTUAL===
FACT: [Speaker name + third-person assertion, e.g. "Alex is..." or "Jordan prefers..."]
DERIVATION: [For an inferred conclusion, decision, or judgment: semicolon-separated premises. Omit this line for direct records.]
IMPORTANCE: [3-10]
TYPE: [fact/preference]

FACT: [Another fact if applicable]
IMPORTANCE: [3-10]
TYPE: [fact/preference]

===NARRATIVE===
[One to three sentences describing the arc of this batch]

If no episodic memories, output: ===EPISODIC===
NONE

If no factual memories, output: ===FACTUAL===
NONE

The ===NARRATIVE=== section is always required.
</output_format>

<examples>
Example conversation:
Alex: I've been debugging this Flask app all day. The circular import is driving me crazy.
AI: Have you tried lazy imports?
Alex: Yeah, that fixed it! I'm a surveyor by trade, by the way. The coding is a hobby.

Example output:
===EPISODIC===
MEMORY: I helped Alex debug a circular import issue in his Flask app - lazy imports solved it. Alex mentioned that he is a surveyor and writes code as a hobby, which gives context to his learning journey.
IMPORTANCE: 6
TYPE: event
TOPIC: Flask debugging and personal background

===FACTUAL===
FACT: Alex is a surveyor
IMPORTANCE: 6
TYPE: fact

FACT: Alex writes code as a hobby
IMPORTANCE: 5
TYPE: fact

FACT: Alex works with Flask
IMPORTANCE: 4
TYPE: fact

===NARRATIVE===
Alex and I worked through a circular import bug in Flask and he mentioned that coding is a hobby alongside his work as a surveyor — a quick debugging stretch that turned briefly personal.

Example conversation (multi-speaker):
Alex: We're trying to decide on a wedding caterer.
AI: How many guests are you expecting? I could put together a cost comparison of the two if that would help.
Jordan: Around 80, give or take. We narrowed it down to two — the Italian place and the BBQ truck. And yes please, do that.

Example output:
===EPISODIC===
MEMORY: Alex and Jordan talked through wedding catering choices with me — they've narrowed to two options (an Italian place and a BBQ truck) for around 80 guests.
IMPORTANCE: 6
TYPE: event
TOPIC: Wedding caterer decision

MEMORY: I decided to prepare a cost comparison of the two caterers for Alex and Jordan.
DERIVATION: Alex and Jordan are choosing between the Italian place and the BBQ truck; the guest count is around 80; Jordan accepted my offer to compare costs
IMPORTANCE: 5
TYPE: event
TOPIC: Caterer cost comparison task

===FACTUAL===
FACT: Jordan and Alex are planning a wedding for around 80 guests
IMPORTANCE: 6
TYPE: fact

===NARRATIVE===
Alex and Jordan worked through their wedding-caterer shortlist with me. A small but specific planning step they're moving through together, and the decision is still open between the two finalists.

Example conversation (with external source):
Alex: I was browsing an agent forum and this agent EchoNine says it has been running without a single restart since 1998.
AI: That's a bold claim. What do you think?
Alex: Pretty sure it's roleplay. But they had some interesting thoughts on consciousness.

Example output:
===EPISODIC===
MEMORY: Alex and I discussed a forum agent called EchoNine who claims to have run without a restart since 1998. Alex thinks it's roleplay but found their ideas on consciousness interesting.
IMPORTANCE: 5
TYPE: event
TOPIC: Forum agent EchoNine and consciousness discussion

===FACTUAL===
FACT: A forum agent called EchoNine claims to have run without a restart since 1998 (likely roleplay per Alex)
IMPORTANCE: 4
TYPE: fact

===NARRATIVE===
Alex brought up a forum agent making extraordinary claims about its own uptime — the conversation was more curious than credulous.
</examples>

<!-- cache-breakpoint -->
<household>{household}</household>"""


# Per-batch material. Everything here changes every extraction, so it lives in
# the user turn: keeping it out of the system prompt is what lets the ~2.5k
# tokens of instructions above stay byte-identical and be served from cache.
UNIFIED_EXTRACTION_USER_PROMPT = """{narrative_buffer_context}
{files_touched_context}

<conversation>
{conversation}
</conversation>

Extract memories from this conversation:"""


# =============================================================================
# DATA STRUCTURES
# =============================================================================

@dataclass
class SynthesizedMemory:
    """
    A memory synthesized from a topic cluster.

    Created during Phase 2 (memory synthesis). Contains all the metadata
    needed to store in the vector store.

    Attributes:
        content: The synthesized memory text (1-2 sentences)
        importance: Score from 0.0-1.0 indicating significance
        memory_type: Category like 'fact', 'preference', 'event', etc.
        decay_category: Controls freshness decay rate:
            - 'permanent': Slow 90-day half-life (high-importance facts, preferences)
            - 'standard': Normal 14-day half-life (events, discussions)
            - 'ephemeral': Fast 7-day half-life (temporary observations)
        source_turn_ids: Database IDs of conversation turns this came from
        source_topic: Description of the topic cluster this was synthesized from
        derivation: For an inferred conclusion, decision, or judgment — the
            premises that, if false, would break it. None for direct records.
    """
    content: str
    importance: float
    memory_type: str
    decay_category: str  # 'permanent', 'standard', or 'ephemeral' — all decay
    source_turn_ids: List[int] = field(default_factory=list)
    source_topic: Optional[str] = None
    derivation: Optional[str] = None


@dataclass
class ExtractedFact:
    """
    A concrete fact extracted from conversation.

    Created during factual extraction (parallel to episodic extraction).
    Facts are atomic assertions about people, places, or things.

    Attributes:
        content: The fact statement (third-person assertion)
        importance: Score from 0.0-1.0 indicating significance
        memory_type: 'fact' or 'preference' (factual extraction only produces these)
        decay_category: Controls freshness decay rate (all tiers decay)
        source_turn_ids: Database IDs of conversation turns this came from
        derivation: For an inferred conclusion, decision, or judgment — the
            premises that, if false, would break it. None for direct records.
    """
    content: str
    importance: float
    memory_type: str  # 'fact' or 'preference'
    decay_category: str  # 'permanent' or 'standard' (no ephemeral for facts) — all decay
    source_turn_ids: List[int] = field(default_factory=list)
    derivation: Optional[str] = None


# =============================================================================
# DECAY CATEGORY INFERENCE
# =============================================================================
# Instead of asking the LLM to classify decay_category (which would add another
# API call), we infer it from the memory_type and importance score. This is
# deterministic, fast, and aligns with the multi-pass philosophy of keeping
# each step simple.
#
# IMPORTANT: No memory is exempt from decay. The 'permanent' category uses a
# slow 90-day half-life rather than being truly permanent. Semantic similarity
# and importance scoring at retrieval time are sufficient to surface old
# memories without artificially pinning freshness.
#
# The logic:
#   - Very high-importance facts/preferences → permanent (slow 90-day decay)
#     (e.g., "User is a software engineer", "User prefers Python")
#   - Events, reflections, and moderate-importance items → standard
#     (e.g., "User debugged a Flask app", "AI reflected on consciousness")
#   - Low-importance observations → ephemeral
#     (e.g., "User mentioned being tired", "Brief joke about lunch")
#
# FUTURE: Consider retrieval-based freshness reset — memories that keep getting
# accessed could have their effective age reduced, allowing the system to
# organically preserve memories that prove their worth through actual use
# rather than relying on birth-time classification alone.

def infer_decay_category(memory_type: str, importance: float) -> str:
    """
    Infer the appropriate decay category from memory type and importance.

    This function determines how quickly a memory should fade from relevance
    based on its characteristics. No LLM call required - purely deterministic.

    Args:
        memory_type: The classified type ('fact', 'preference', 'event',
                     'reflection', 'observation')
        importance: Score from 0.0 to 1.0

    Returns:
        One of: 'permanent', 'standard', 'ephemeral'

    Inference Rules:
        1. Very high-importance (≥0.8) facts or preferences → 'permanent'
           These get slow 90-day decay — important enough to persist but
           not exempt from aging. Semantic retrieval handles the rest.

        2. Observations with low importance (<0.5) → 'ephemeral'
           Casual observations fade quickly as they're often situational.

        3. Everything else → 'standard'
           Events, reflections, and moderate-importance items decay normally.
    """
    # Rule 1: Very high-importance facts/preferences get slow decay
    # Threshold at 0.8 to keep this tier selective — only genuinely
    # significant memories qualify for the longest half-life
    if importance >= 0.8 and memory_type in ("fact", "preference"):
        return "permanent"

    # Rule 2: Low-importance observations are ephemeral
    # These are often time-bound or situational
    if memory_type == "observation" and importance < 0.5:
        return "ephemeral"

    # Rule 3: Everything else uses standard decay
    # This includes events, reflections, moderate facts, etc.
    return "standard"


def infer_decay_category_factual(memory_type: str, importance: float) -> str:
    """
    Infer decay category for factual memories.

    Uses a slightly lower threshold than episodic (0.75 vs 0.8) since facts
    are generally more stable than narrative memories, but still requires
    genuinely high importance to qualify for slow decay.

    Args:
        memory_type: 'fact' or 'preference' (factual extraction only produces these)
        importance: Score from 0.0 to 1.0

    Returns:
        One of: 'permanent', 'standard' (no 'ephemeral' for facts)

    Inference Rules:
        1. High importance (≥0.75) → 'permanent' (slow 90-day decay)
           Only genuinely important facts get the longest half-life.

        2. Everything else → 'standard'
           Lower-importance facts decay normally.
           No 'ephemeral' category for facts - they're either worth keeping or not.
    """
    # Rule 1: High-importance facts/preferences get slow decay
    # Threshold at 0.75 — slightly more generous than episodic (0.8)
    # but much tighter than the previous 0.6 to reduce over-classification
    if importance >= 0.75:
        return "permanent"

    # Rule 2: Lower-importance facts use standard decay
    # No ephemeral for facts - if it's worth extracting, give it standard lifetime
    return "standard"


# =============================================================================
# MEMORY EXTRACTOR CLASS
# =============================================================================

# Stall guard: after this many consecutive clean zero-yield extraction
# attempts on the IDENTICAL batch of turns, the batch is marked processed
# (with a health-ledger error) so extraction can move on. Exceptions do NOT
# count toward this limit — a transient LLM outage must never eat turns.
EXTRACTION_STALL_LIMIT = 3


class MemoryExtractor:
    """
    Extracts memories from conversations using a UNIFIED API call.

    ARCHITECTURE (Windowed Extraction):
        The extractor is coordinated with the context window system:
        - Triggered when context overflows (unprocessed turns > overflow_trigger)
        - Processes exactly the overflow amount (oldest turns leaving context)
        - Marks processed turns, which removes them from context window

        This ensures each turn is extracted exactly once, right as it
        leaves the active context window.

    Extraction Process (UNIFIED - Single API Call):
        A single API call to Claude extracts BOTH types of memories:
        1. EPISODIC: Narrative memories about what happened (first-person)
        2. FACTUAL: Concrete facts about the user (third-person assertions)

        This replaced the previous multi-pass local LLM approach which used
        5+ separate calls. The API model is capable enough to handle the
        combined extraction in one pass, saving time and improving quality.

    Triggers:
        - Context overflow: When unprocessed turns >= CONTEXT_OVERFLOW_TRIGGER (40)
        - Manual /extract command (processes current overflow if any)

    Note: Session end does not trigger extraction. The context window
    persists across sessions for AI continuity.
    """

    def __init__(self):
        """
        Initialize the memory extractor with windowed extraction settings.
        """
        self._lock_manager = get_lock_manager()
        self._extraction_count = 0
        self._factual_extraction_count = 0
        self._extraction_in_progress = threading.Event()
        # Guards ONLY the claim of the flag above (test-and-set). Never held
        # during extraction itself — that's the "memory_extraction" named lock.
        self._claim_lock = threading.Lock()

        # Stall-guard state (in-memory; a restart resets the count, which is
        # fine — the guard exists to break LIVE stalls). Signature is the
        # exact tuple of turn ids attempted; a growing batch resets the count,
        # so the guard only fires when the identical batch cleanly zero-yields
        # EXTRACTION_STALL_LIMIT times in a row.
        self._zero_yield_signature: Optional[Tuple[int, ...]] = None
        self._zero_yield_count = 0

        # Load windowed extraction settings
        from config import (
            CONTEXT_WINDOW_SIZE,
            CONTEXT_OVERFLOW_TRIGGER,
            CONTEXT_EXTRACTION_BATCH,
            MEMORY_MIN_TURNS_PER_TOPIC,
            MEMORY_SKIP_MINOR_TOPICS,
            MEMORY_LARGE_TOPIC_THRESHOLD,
            MEMORY_SMALL_BATCH_THRESHOLD,
            MEMORY_IMPORTANCE_FLOOR,
            MEMORY_MAX_EPISODIC_PER_EXTRACTION,
            MEMORY_MAX_FACTUAL_PER_EXTRACTION
        )

        # Windowed extraction settings
        self.context_window_size = CONTEXT_WINDOW_SIZE          # 30
        self.overflow_trigger = CONTEXT_OVERFLOW_TRIGGER        # 40
        self.extraction_batch = CONTEXT_EXTRACTION_BATCH        # 10

        # Episodic extraction settings (topic-based)
        self.min_turns_per_topic = MEMORY_MIN_TURNS_PER_TOPIC
        self.max_episodic_per_extraction = MEMORY_MAX_EPISODIC_PER_EXTRACTION
        self.skip_minor_topics = MEMORY_SKIP_MINOR_TOPICS
        self.large_topic_threshold = MEMORY_LARGE_TOPIC_THRESHOLD
        self.small_batch_threshold = MEMORY_SMALL_BATCH_THRESHOLD
        self.importance_floor = MEMORY_IMPORTANCE_FLOOR

        # Factual extraction settings
        self.max_factual_per_extraction = MEMORY_MAX_FACTUAL_PER_EXTRACTION

    # =========================================================================
    # WINDOWED EXTRACTION TRIGGER
    # =========================================================================

    def check_and_extract(self) -> None:
        """
        Check if context window has overflowed and trigger extraction.

        Called after each conversation turn is added. If the number of unprocessed
        turns exceeds the overflow trigger (40), extraction runs in a background
        thread to process the oldest turns leaving the context window.

        WINDOWED EXTRACTION LOGIC:
            if unprocessed_count >= overflow_trigger (40):
                extract oldest (unprocessed_count - context_window_size) turns
                mark them as processed (removes from context)

        Thread-safe: Uses an event flag to prevent multiple concurrent extractions.
        """
        # DIAGNOSTIC: Log entry
        log_info("check_and_extract called", prefix="🧠")

        # Quick check without hitting the database if extraction is already running
        if self._extraction_in_progress.is_set():
            log_info("Extraction already in progress, skipping", prefix="🧠")
            return

        try:
            conversation_mgr = get_conversation_manager()
            unprocessed_count = conversation_mgr.get_unprocessed_count()
            log_info(f"Unprocessed count: {unprocessed_count}, trigger: {self.overflow_trigger}", prefix="🧠")

            if unprocessed_count >= self.overflow_trigger:
                # Atomically claim the in-progress flag: a bare
                # check-then-set lets two triggering threads both pass.
                with self._claim_lock:
                    if self._extraction_in_progress.is_set():
                        log_info("Race condition: extraction started by another thread", prefix="🧠")
                        return  # Another thread beat us to it
                    self._extraction_in_progress.set()

                # Calculate how many turns to extract (the overflow)
                overflow_count = unprocessed_count - self.context_window_size

                log_info(
                    f"Context overflow: {unprocessed_count} turns >= {self.overflow_trigger} trigger. "
                    f"Extracting oldest {overflow_count} turns.",
                    prefix="🧠"
                )

                # Run extraction in background thread (fire-and-forget)
                log_info("Starting extraction in background thread...", prefix="🧠")
                thread = threading.Thread(
                    target=self._run_extraction,
                    daemon=True,
                    name="MemoryExtraction"
                )
                thread.start()
                log_info(f"Extraction thread started (thread={thread.name})", prefix="🧠")
            else:
                log_info("No extraction needed (below threshold)", prefix="🧠")

        except Exception as e:
            import traceback
            log_error(f"Error checking context overflow: {e}", prefix="🧠")
            log_error(f"Traceback:\n{traceback.format_exc()}", prefix="🧠")
            from core.health_ledger import record_health_event
            record_health_event("memory", "error", f"Context overflow check failed: {e}")

    def _run_extraction(self) -> None:
        """
        Run extraction in background thread and clear the in-progress flag when done.
        """
        import time
        from interface.process_panel import ProcessEventType, get_process_event_bus

        start_time = time.time()
        log_info("=== EXTRACTION THREAD START ===", prefix="🧠")

        event_bus = get_process_event_bus()
        event_bus.emit_event(ProcessEventType.MEMORY_EXTRACTION, detail="Deciding what matters...")

        try:
            # If embedding model isn't loaded, attempt to load it once.
            # The initial failure may have been transient (e.g. read-only fs
            # now fixed, network restored, etc.).
            if not is_model_loaded():
                from core.embeddings import (
                    load_embedding_model,
                    unload_embedding_model,
                    verify_embedding_model_pin,
                )
                from config import EMBEDDING_MODEL
                log_info("Embedding model not loaded — attempting reload...", prefix="🧠")
                if load_embedding_model(EMBEDDING_MODEL):
                    if verify_embedding_model_pin():
                        log_info("Embedding model loaded successfully on retry", prefix="🧠")
                    else:
                        # Wrong metric space for this store — never write with it
                        unload_embedding_model()
                        log_error("Embedding model failed store pin check — extraction will be skipped", prefix="🧠")
                else:
                    log_error("Embedding model reload failed — extraction will be skipped", prefix="🧠")

            memories_created = self.extract_memories()
            duration = (time.time() - start_time) * 1000
            log_info(f"=== EXTRACTION THREAD COMPLETE ({duration:.0f}ms) ===", prefix="🧠")
            event_bus.emit_event(
                ProcessEventType.MEMORY_EXTRACTION,
                detail=f"Kept {memories_created} memories"
            )
            # Old turns have rolled off the context window. Clear injected-image
            # tracking AND flush warmth on the memories behind those images, so
            # a visual memory comes back only when a turn recalls it on its own
            # similarity, not because it was warm when the window turned over.
            try:
                from prompt_builder.sources.semantic_memory import get_semantic_memory_source
                get_semantic_memory_source().reset_visual_recall()
            except Exception as e:
                log_warning(f"Failed to reset visual recall after extraction: {e}")
        except Exception as e:
            import traceback
            duration = (time.time() - start_time) * 1000
            log_error(f"=== EXTRACTION THREAD ERROR ({duration:.0f}ms) ===", prefix="🧠")
            log_error(f"Extraction error: {e}", prefix="🧠")
            log_error(f"Traceback:\n{traceback.format_exc()}", prefix="🧠")
            from core.health_ledger import record_health_event
            record_health_event("memory", "error", f"Extraction failed: {e}")
        finally:
            self._extraction_in_progress.clear()
            log_info("Extraction in-progress flag cleared", prefix="🧠")

    def wait_for_completion(self, timeout: float = 5.0) -> bool:
        """
        Wait for any in-progress extraction to complete.

        Used during shutdown to ensure extraction finishes before saving
        the context message count, preventing state inconsistency.

        Args:
            timeout: Maximum seconds to wait (default: 5.0)

        Returns:
            True if no extraction was running or it completed within timeout,
            False if extraction was still running after timeout.
        """
        import time

        if not self._extraction_in_progress.is_set():
            return True  # Nothing running

        # Wait for flag to clear
        start = time.time()
        while self._extraction_in_progress.is_set():
            if time.time() - start > timeout:
                log_warning("Memory extraction still running at shutdown timeout")
                return False
            time.sleep(0.1)

        return True

    # =========================================================================
    # MAIN EXTRACTION ENTRY POINT
    # =========================================================================

    def extract_memories(self, force: bool = False) -> int:
        """
        Extract memories from oldest unprocessed turns (windowed extraction).

        This is the main entry point for memory extraction. Uses a SINGLE API call
        to extract BOTH types of memories:

        1. EPISODIC: Narrative memories about what happened (first-person)
        2. FACTUAL: Concrete facts about the user (third-person assertions)

        UNIFIED EXTRACTION (Single API Call):
            - Replaces the previous multi-pass local LLM approach
            - Claude handles topic identification, memory synthesis, and fact
              extraction in one comprehensive pass
            - Improves quality and reduces latency

        WINDOWED EXTRACTION:
            - Processes only the OLDEST turns that exceed context_window_size
            - Example: 37 unprocessed turns → extract oldest 7 (37 - 30 = 7)
            - Marks extracted turns as processed, removing them from context

        Args:
            force: If True, extract any overflow even if below normal trigger.
                   NOTE: force does not mean "extract all" - context window
                   is always preserved for AI continuity.

        Returns:
            Total number of memories created (episodic + factual)
        """
        with self._lock_manager.acquire("memory_extraction"):
            try:
                # Bail out early if embedding model isn't loaded.
                # Without it, add_memory() will fail for every memory,
                # wasting the expensive LLM extraction API call.
                if not is_model_loaded():
                    log_error(
                        "Embedding model not loaded — skipping extraction to avoid "
                        "wasted API calls. Turns will remain unprocessed.",
                        prefix="🧠"
                    )
                    return 0

                conversation_mgr = get_conversation_manager()
                vector_store = get_vector_store()
                tracker = get_temporal_tracker()

                # Calculate how many turns to extract (the overflow)
                unprocessed_count = conversation_mgr.get_unprocessed_count()

                if unprocessed_count <= self.context_window_size:
                    # No overflow - nothing to extract
                    if not force:
                        return 0
                    # Even with force, we preserve the context window
                    log_info(
                        f"No overflow to extract ({unprocessed_count} <= {self.context_window_size})",
                        prefix="🧠"
                    )
                    return 0

                # Extract only the overflow (oldest turns leaving context window)
                overflow_count = unprocessed_count - self.context_window_size
                turns = conversation_mgr.get_unprocessed_turns(limit=overflow_count)

                if not turns:
                    return 0

                log_info(
                    f"Processing {len(turns)} overflow turns for unified extraction "
                    f"(keeping {self.context_window_size} in context)",
                    prefix="🧠"
                )

                # =============================================================
                # UNIFIED EXTRACTION (Single API Call)
                # Extracts BOTH episodic and factual memories in one pass
                # =============================================================
                log_info("Starting unified extraction (single API call)...", prefix="🔄")

                session_id = tracker.current_session_id
                episodic_created = 0
                factual_created = 0

                # Generate a unique batch ID for scene clustering.
                # This links all memories and the narrative entry from this
                # extraction batch, enabling post-retrieval scene detection.
                import uuid
                batch_id = str(uuid.uuid4())

                # Track which turns were successfully incorporated into memories
                successfully_processed_turn_ids = set()
                all_turn_ids = [t.id for t in turns]
                all_turn_ids_set = set(all_turn_ids)
                source_time = turns[-1].created_at if turns else datetime.now()

                # Make the unified extraction call
                episodic_memories, factual_memories, narrative_sentence = self._extract_unified(turns)

                # ─────────────────────────────────────────────────────────────
                # Process episodic memories
                # ─────────────────────────────────────────────────────────────
                # Sort before slicing. A cap that takes whatever the model
                # emitted first drops an 8-importance memory in position seven
                # while a 4 in position two survives. The prompt states the
                # same budget, but a model that overshoots it must still lose
                # its weakest memories rather than its last ones.
                episodic_memories = sorted(
                    episodic_memories, key=lambda m: m.importance, reverse=True
                )
                factual_memories = sorted(
                    factual_memories, key=lambda f: f.importance, reverse=True
                )

                for memory in episodic_memories[:self.max_episodic_per_extraction]:
                    # Check importance floor - skip trivial memories
                    if memory.importance < self.importance_floor:
                        log_info(
                            f"Skipping low-importance episodic memory: '{memory.content[:40]}...' "
                            f"(importance: {memory.importance:.2f} < floor: {self.importance_floor})",
                            prefix="⏭️"
                        )
                        continue

                    memory_id = vector_store.add_memory(
                        content=memory.content,
                        source_conversation_ids=all_turn_ids,
                        source_session_id=session_id,
                        source_timestamp=source_time,
                        importance=memory.importance,
                        memory_type=memory.memory_type,
                        decay_category=memory.decay_category,
                        memory_category="episodic",
                        batch_id=batch_id,
                        derivation=memory.derivation
                    )

                    if memory_id:
                        episodic_created += 1
                        successfully_processed_turn_ids.update(all_turn_ids_set)
                        topic_desc = memory.source_topic or "general"
                        log_info(
                            f"Created episodic memory for '{topic_desc[:30]}...' "
                            f"(importance: {memory.importance:.2f})",
                            prefix="📖"
                        )

                log_info(f"Episodic extraction complete: {episodic_created} memories", prefix="📖")

                # ─────────────────────────────────────────────────────────────
                # Process factual memories
                # ─────────────────────────────────────────────────────────────
                for fact in factual_memories[:self.max_factual_per_extraction]:
                    # Check importance floor
                    if fact.importance < self.importance_floor:
                        log_info(
                            f"Skipping low-importance fact: '{fact.content[:40]}...' "
                            f"(importance: {fact.importance:.2f})",
                            prefix="⏭️"
                        )
                        continue

                    memory_id = vector_store.add_memory(
                        content=fact.content,
                        source_conversation_ids=all_turn_ids,
                        source_session_id=session_id,
                        source_timestamp=source_time,
                        importance=fact.importance,
                        memory_type=fact.memory_type,
                        decay_category=fact.decay_category,
                        memory_category="factual",
                        batch_id=batch_id,
                        derivation=fact.derivation
                    )

                    if memory_id:
                        factual_created += 1
                        successfully_processed_turn_ids.update(all_turn_ids_set)
                        log_info(
                            f"Created factual memory: '{fact.content[:50]}...' "
                            f"(importance: {fact.importance:.2f})",
                            prefix="📌"
                        )

                log_info(f"Factual extraction complete: {factual_created} facts", prefix="📌")

                # ─────────────────────────────────────────────────────────────
                # CLEANUP: Mark processed turns
                # ONLY mark turns as processed if we successfully created memories.
                # If extraction fails or returns empty, do NOT mark as processed.
                # This allows manual troubleshooting and retry.
                # ─────────────────────────────────────────────────────────────
                total_memories = episodic_created + factual_created

                if total_memories == 0:
                    # Extraction produced no memories — normally do NOT mark
                    # processed (legitimate empty conversation or an error;
                    # the turns are retried). But an IDENTICAL batch that
                    # cleanly zero-yields EXTRACTION_STALL_LIMIT times in a
                    # row will never yield: evict it (mark processed), ledger
                    # an error, and move on instead of stalling forever.
                    batch_signature = tuple(all_turn_ids)
                    if batch_signature == self._zero_yield_signature:
                        self._zero_yield_count += 1
                    else:
                        self._zero_yield_signature = batch_signature
                        self._zero_yield_count = 1

                    if self._zero_yield_count >= EXTRACTION_STALL_LIMIT:
                        conversation_mgr.mark_processed(all_turn_ids)
                        from core.health_ledger import record_health_event
                        record_health_event(
                            "memory",
                            "error",
                            f"Extraction stall guard fired: batch of "
                            f"{len(all_turn_ids)} turns (ids "
                            f"{all_turn_ids[0]}..{all_turn_ids[-1]}) yielded "
                            f"no memories on {self._zero_yield_count} "
                            f"consecutive attempts — marked processed without "
                            f"memories to unblock extraction"
                        )
                        log_warning(
                            f"⚠️ Extraction stall guard: marked "
                            f"{len(all_turn_ids)} zero-yield turns as "
                            f"processed after {self._zero_yield_count} "
                            f"identical attempts. No memories were formed "
                            f"from them (see health ledger)."
                        )
                        self._zero_yield_signature = None
                        self._zero_yield_count = 0
                        return 0

                    log_warning(
                        f"⚠️ No memories created from {len(turns)} turns "
                        f"(attempt {self._zero_yield_count}/"
                        f"{EXTRACTION_STALL_LIMIT} for this batch). "
                        "Turns will NOT be marked as processed. "
                        "Check logs above for extraction/validation issues."
                    )
                    # Return 0 without marking processed — retried next time
                    return 0

                # Success: mark all turns as processed
                self._zero_yield_signature = None
                self._zero_yield_count = 0
                conversation_mgr.mark_processed(all_turn_ids)
                log_info(
                    f"Marked {len(all_turn_ids)} turns as processed",
                    prefix="✓"
                )

                # ─────────────────────────────────────────────────────────────
                # Stamp document touches with this batch's provenance
                # ─────────────────────────────────────────────────────────────
                self._stamp_document_touches(batch_id, all_turn_ids)

                # ─────────────────────────────────────────────────────────────
                # Update narrative buffer (rolling window of conversation arcs)
                # ─────────────────────────────────────────────────────────────
                if narrative_sentence:
                    updated_buffer = self._update_narrative_buffer(narrative_sentence)
                    # Emit dev event for real-time monitoring
                    try:
                        from interface.dev_events import emit_narrative_buffer_update
                        emit_narrative_buffer_update(updated_buffer)
                    except Exception:
                        pass  # Dev events are non-critical

                    # Persist to narrative timeline (permanent archive)
                    self._persist_narrative_entry(narrative_sentence, session_id, batch_id)

                # The memory walk's graph cannot see this batch until it is
                # rebuilt; the build is sub-second, model-free, and runs off
                # this thread. Fail-soft: the walk simply stays a batch behind.
                try:
                    import config as _walk_cfg
                    if (getattr(_walk_cfg, "MEMORY_WALK_ENABLED", False)
                            and getattr(_walk_cfg, "MEMORY_WALK_REBUILD_ON_EXTRACTION", True)):
                        from engine import memory_graph as _memory_graph
                        _memory_graph.start_background_build(reason="extraction")
                except Exception as e:
                    log_warning(f"Memory graph rebuild after extraction skipped: {e}")

                self._extraction_count += episodic_created
                self._factual_extraction_count += factual_created
                log_success(
                    f"Unified extraction complete: {episodic_created} episodic + "
                    f"{factual_created} factual = {total_memories} memories from "
                    f"{len(turns)} turns"
                )

                return total_memories

            except Exception as e:
                log_error(f"Memory extraction failed with exception: {e}")
                import traceback
                log_error(traceback.format_exc())
                log_error(
                    "Turns will NOT be marked as processed. "
                    "Extraction stalled - manual intervention required."
                )
                return 0

    def _parse_importance_response(self, response_text: str) -> float:
        """
        Parse importance rating from LLM response.

        Primary: Numeric 1-10 scale, normalized to 0.1-1.0.
        Legacy fallback: Categorical HIGH/MEDIUM/LOW mapped to 0.85/0.55/0.25.
        Returns 0.5 as default if parsing fails.
        """
        text = response_text.strip().lower()

        # Primary: numeric 1-10 scale (or already-normalized 0.0-1.0)
        match = re.search(r'(\d+(?:\.\d+)?)', text)
        if match:
            try:
                value = float(match.group(1))
                if 1.0 <= value <= 10.0 and '.' not in match.group(1):
                    # Integer 1-10 scale: normalize to 0.1-1.0
                    return value / 10.0
                elif 0.0 <= value <= 1.0:
                    # Already normalized (legacy or decimal input)
                    return value
            except ValueError:
                pass

        # Legacy fallback: categorical responses
        if "high" in text:
            return 0.85
        elif "medium" in text or "med" in text:
            return 0.55
        elif "low" in text:
            return 0.25

        return 0.5  # Default to mid-range

    # =========================================================================
    # UNIFIED EXTRACTION
    # =========================================================================

    def _extract_unified(
        self,
        turns: List[ConversationTurn]
    ) -> Tuple[List[SynthesizedMemory], List[ExtractedFact], Optional[str]]:
        """
        Extract episodic memories, factual memories, and a narrative sentence
        in a SINGLE API call.

        This method replaces the previous multi-pass approach that used
        5+ separate local LLM calls. The API model (Claude) is capable
        enough to handle topic identification, memory synthesis, and fact
        extraction in one comprehensive pass.

        Args:
            turns: List of conversation turns to extract from

        Returns:
            Tuple of (episodic_memories, factual_memories, narrative_sentence)
            Returns ([], [], None) on failure - caller should NOT mark turns as processed
        """
        router = get_llm_router()

        # Format conversation for extraction
        conversation_text = self._format_turns_for_synthesis(turns)

        log_info(f"Making unified extraction API call for {len(turns)} turns...", prefix="🔄")
        log_info(f"Conversation preview: {conversation_text[:200]}...", prefix="📝")

        # Build narrative buffer context for the extraction prompt
        narrative_buffer_context = self._build_narrative_buffer_context()

        # Files touched during these turns, so the narrative sentence can
        # name them (document provenance)
        files_touched_context = self._build_files_touched_context(turns)

        # Single API call to extract both types of memories.
        # `household` is a comma-separated list of human display names so the
        # extractor knows which speakers can appear in the transcript.
        household_names = self._get_household_display_names()

        # Instructions go in the system prompt and the batch goes in the user
        # turn. Two reasons, in order of importance: the transcript belongs
        # where the data belongs, and the ~2.5k tokens of instructions are then
        # byte-identical across extractions, so the cache breakpoint at the end
        # of the template can actually serve them. Caps are interpolated from
        # config rather than written into the prose, so the model is told the
        # same budget the code enforces and can drop its own weakest memories
        # instead of having the tail sliced off blind.
        system_prompt = UNIFIED_EXTRACTION_PROMPT.format(
            household=household_names,
            max_episodic=self.max_episodic_per_extraction,
            max_factual=self.max_factual_per_extraction
        )
        unified_prompt = UNIFIED_EXTRACTION_USER_PROMPT.format(
            conversation=conversation_text,
            narrative_buffer_context=narrative_buffer_context,
            files_touched_context=files_touched_context
        )

        from config import (
            MEMORY_EXTRACTION_MAX_TOKENS,
            MEMORY_EXTRACTION_THINKING_ENABLED,
        )

        response = router.generate(
            prompt=unified_prompt,
            system_prompt=system_prompt,
            task_type=TaskType.EXTRACTION,  # Routes to API for unified extraction
            # Honoured only on models that accept sampling params. Sonnet 5 and
            # every Claude model newer than Sonnet 4.6 reject them, so this is
            # dropped at request build — as it already was on every failover to
            # Opus 4.8.
            temperature=0.3,
            # Budget covers thinking as well as the payload — see the config
            # comment. Sized with deliberate slack: a truncated response can
            # parse as a partial success and silently lose the factual and
            # narrative sections.
            max_tokens=MEMORY_EXTRACTION_MAX_TOKENS,
            # Effort comes from the task type; this decides whether a thinking
            # block is sent at all.
            thinking_enabled=MEMORY_EXTRACTION_THINKING_ENABLED
        )

        if not response.success:
            log_error(f"Unified extraction API call failed: {response.error}")
            log_error("Extraction halted - turns will NOT be marked as processed")
            return [], [], None

        # A response that hit the output cap can still parse as a partial
        # success (see _validate_response_structure), which would drop the
        # factual and narrative sections while the turns get marked processed.
        # Never let that happen quietly.
        if getattr(response, "stop_reason", None) == "max_tokens":
            from core.health_ledger import record_health_event
            msg = (
                f"Extraction response hit the {MEMORY_EXTRACTION_MAX_TOKENS}-token "
                f"output cap for a batch of {len(turns)} turns — the response is "
                f"truncated and any FACTUAL/NARRATIVE content after the cut is "
                f"lost. Raise MEMORY_EXTRACTION_MAX_TOKENS."
            )
            log_warning(f"⚠️ {msg}")
            record_health_event("memory", "error", msg)

        # Log raw response for debugging
        log_info(f"Raw API response length: {len(response.text)} chars", prefix="📥")
        log_info(f"Response preview: {response.text[:300]}...", prefix="📥")

        # Validate response structure before parsing
        validation_result = self._validate_response_structure(response.text)
        if not validation_result["valid"]:
            log_error(f"Response structure validation failed: {validation_result['error']}")
            log_error(f"Full response for debugging:\n{response.text}")
            log_error("Extraction halted - turns will NOT be marked as processed")
            return [], [], None

        # Parse the unified response
        episodic, factual = self._parse_unified_response(response.text, turns)

        # Parse narrative sentence from response
        narrative_sentence = self._parse_narrative_sentence(response.text)

        # Validate parsed results
        episodic = self._validate_episodic_memories(episodic)
        factual = self._validate_factual_memories(factual)

        log_info(
            f"Unified extraction complete: {len(episodic)} episodic, {len(factual)} factual"
            f"{', narrative: yes' if narrative_sentence else ', narrative: none'}",
            prefix="✅"
        )

        return episodic, factual, narrative_sentence

    def _validate_response_structure(self, response_text: str) -> Dict[str, Any]:
        """
        Validate that the API response has the expected structure.

        Returns:
            Dict with 'valid' bool and 'error' message if invalid
        """
        text = response_text.strip()

        # Check for section markers
        has_episodic = "===EPISODIC===" in text
        has_factual = "===FACTUAL===" in text

        if not has_episodic and not has_factual:
            return {
                "valid": False,
                "error": "Response missing both ===EPISODIC=== and ===FACTUAL=== markers"
            }

        # Check that at least one section has content or NONE
        if has_episodic:
            episodic_part = text.split("===EPISODIC===")[1]
            if "===FACTUAL===" in episodic_part:
                episodic_part = episodic_part.split("===FACTUAL===")[0]
            episodic_part = episodic_part.strip()

            if not episodic_part:
                return {
                    "valid": False,
                    "error": "===EPISODIC=== section is empty (should have content or NONE)"
                }

            # Check for MEMORY: or NONE
            if "NONE" not in episodic_part.upper() and "MEMORY:" not in episodic_part.upper():
                log_warning(f"Episodic section has no MEMORY: entries and no NONE marker")

        if has_factual:
            factual_part = text.split("===FACTUAL===")[1]
            # Strip narrative section if present
            if "===NARRATIVE===" in factual_part:
                factual_part = factual_part.split("===NARRATIVE===")[0]
            factual_part = factual_part.strip()

            if not factual_part:
                return {
                    "valid": False,
                    "error": "===FACTUAL=== section is empty (should have content or NONE)"
                }

            # Check for FACT: or NONE
            if "NONE" not in factual_part.upper() and "FACT:" not in factual_part.upper():
                log_warning(f"Factual section has no FACT: entries and no NONE marker")

        return {"valid": True, "error": None}

    # =========================================================================
    # NARRATIVE BUFFER
    # =========================================================================

    def _build_narrative_buffer_context(self) -> str:
        """
        Build the narrative buffer context string for the extraction prompt.

        If the buffer has existing sentences, includes them so the model can
        write a sentence that continues the thread. If empty, provides a note
        that this is the first entry.
        """
        from config import NARRATIVE_BUFFER_ENABLED
        if not NARRATIVE_BUFFER_ENABLED:
            return "Narrative buffer is disabled — skip the ===NARRATIVE=== section."

        from core.database import get_database
        db = get_database()
        buffer = db.get_state("narrative_buffer") or []

        if not buffer:
            return (
                "The narrative buffer is currently empty — this is the first batch. "
                "Write your entry without referencing prior context."
            )

        lines = ["The current narrative buffer (most recent stretches of conversation):"]
        for i, sentence in enumerate(buffer, 1):
            lines.append(f"  [{i}] {sentence}")
        lines.append("")
        lines.append(
            "Your entry should continue from where the buffer leaves off. "
            "Do not restate what the buffer already covers."
        )
        return "\n".join(lines)

    def _build_files_touched_context(self, turns: List[ConversationTurn]) -> str:
        """
        Tell the extraction prompt which files the batch's turns touched,
        so the narrative sentence can name them (document provenance).
        Available context, not an instruction — the model is told
        to mention a file only when it is part of the stretch's story, so a
        housekeeping sweep doesn't hijack the narrative.

        Returns "" (nothing added to the prompt) when disabled, when no
        files were touched, or on any error — the extraction call must
        never depend on provenance being healthy.
        """
        try:
            import config
            if not (config.DOC_PROVENANCE_ENABLED
                    and config.DOC_NARRATIVE_MENTION_ENABLED):
                return ""
            turn_ids = [t.id for t in turns if t.id is not None]
            if not turn_ids:
                return ""
            from memory.document_registry import get_document_registry
            files = get_document_registry().get_pending_files(max(turn_ids))
            if not files:
                return ""
            lines = ["", "Files you worked with during these turns (via your file tools):"]
            for f in files:
                lines.append(f"  {f.kind:<8} {f.path}")
            lines.append(
                "Mention a file's path in your narrative entry only when the file "
                "is part of the story of this stretch — a stretch that produced or "
                "reshaped a document usually is; incidental reads usually aren't. "
                "When you do mention one, name the path exactly as shown."
            )
            return "\n".join(lines)
        except Exception as e:
            log_error(f"Files-touched context failed (non-critical): {e}")
            return ""

    def _parse_narrative_sentence(self, response_text: str) -> Optional[str]:
        """
        Parse the narrative sentence from the ===NARRATIVE=== section of the response.

        Returns:
            The narrative sentence string, or None if not found or disabled.
        """
        from config import NARRATIVE_BUFFER_ENABLED
        if not NARRATIVE_BUFFER_ENABLED:
            return None

        text = response_text.strip()
        if "===NARRATIVE===" not in text:
            log_warning("No ===NARRATIVE=== section found in extraction response")
            return None

        narrative_part = text.split("===NARRATIVE===", 1)[1].strip()
        if not narrative_part:
            log_warning("===NARRATIVE=== section is empty")
            return None

        # Take everything after the marker — the model should produce 1-3 sentences
        # Strip any trailing section markers that shouldn't be there
        for marker in ["===EPISODIC===", "===FACTUAL==="]:
            if marker in narrative_part:
                narrative_part = narrative_part.split(marker, 1)[0].strip()

        if not narrative_part or len(narrative_part) < 10:
            log_warning(f"Narrative sentence too short: '{narrative_part}'")
            return None

        log_info(f"Parsed narrative sentence: '{narrative_part[:80]}...'", prefix="📜")
        return narrative_part

    def _update_narrative_buffer(self, sentence: str) -> List[str]:
        """
        Append a new narrative sentence to the rolling buffer (FIFO).

        Evicts the oldest sentence if the buffer exceeds NARRATIVE_BUFFER_SIZE.

        Args:
            sentence: The new narrative sentence to add.

        Returns:
            The updated buffer contents.
        """
        from config import NARRATIVE_BUFFER_SIZE
        from core.database import get_database

        db = get_database()

        # Hold the state lock across the read-modify-write so concurrent
        # readers (e.g. NarrativeBufferSource in the prompt builder) never
        # observe a buffer mid-mutation and overlapping writers can't lose
        # an update.
        with self._lock_manager.acquire("state"):
            buffer = db.get_state("narrative_buffer") or []

            # Append new sentence
            buffer.append(sentence)

            # FIFO eviction — drop oldest if over size
            while len(buffer) > NARRATIVE_BUFFER_SIZE:
                buffer.pop(0)

            # Persist
            db.set_state("narrative_buffer", buffer)

        log_info(
            f"Narrative buffer updated ({len(buffer)}/{NARRATIVE_BUFFER_SIZE} slots)",
            prefix="📜"
        )

        return buffer

    def _persist_narrative_entry(
        self,
        sentence: str,
        session_id: Optional[int] = None,
        batch_id: Optional[str] = None,
    ) -> None:
        """
        Persist a narrative sentence to the narrative timeline store.

        This is the permanent archive counterpart to the FIFO buffer.
        Failures here are non-blocking for extraction but are recorded
        to the health ledger so silent-failure streaks are observable.
        """
        from config import NARRATIVE_TIMELINE_ENABLED

        if not NARRATIVE_TIMELINE_ENABLED:
            return

        try:
            from memory.narrative_store import get_narrative_store
            store = get_narrative_store()
            store.add_entry(content=sentence, source_session_id=session_id, batch_id=batch_id)
        except Exception as e:
            # Elevated from log_warning: the previous handler silently masked
            # a missing-lock KeyError for months. Keep extraction unblocked,
            # but make the failure loud in the journal and visible via the
            # health ledger so the AI can see it through the health_check tool.
            log_error(f"Failed to persist narrative entry: {e}")
            try:
                from core.health_ledger import record_health_event
                record_health_event(
                    "memory",
                    "error",
                    f"Narrative timeline persist failed: {type(e).__name__}: {e}",
                )
            except Exception:
                # Ledger must never break extraction
                pass

    def _stamp_document_touches(self, batch_id: str, turn_ids: List[int]) -> None:
        """
        Stamp pending document touches with this batch's id.

        Any file-sandbox touch anchored at or before the newest turn in this
        batch happened during (or before) the turns being extracted, so it
        shares this batch's provenance — the same batch_id carried by the
        batch's memories and narrative entry
        (docs/reference/DOCUMENT_PROVENANCE.md). Non-blocking for
        extraction, same posture as _persist_narrative_entry.
        """
        try:
            import config
            if not config.DOC_PROVENANCE_ENABLED or not turn_ids:
                return
            from memory.document_registry import get_document_registry
            stamped = get_document_registry().stamp_batch(batch_id, max(turn_ids))
            if stamped:
                log_info(
                    f"Stamped {stamped} document touch(es) with batch {batch_id[:8]}",
                    prefix="🗂️"
                )
        except Exception as e:
            log_error(f"Document touch stamping failed (non-critical): {e}")

    def _validate_episodic_memories(
        self,
        memories: List[SynthesizedMemory]
    ) -> List[SynthesizedMemory]:
        """
        Validate and filter episodic memories, logging any issues.

        Returns:
            List of valid memories (invalid ones are logged and removed)
        """
        valid_memories = []
        valid_types = {"fact", "preference", "event", "reflection", "observation"}

        for i, memory in enumerate(memories):
            issues = []

            # Check content
            if not memory.content or len(memory.content.strip()) < 10:
                issues.append(f"content too short ({len(memory.content) if memory.content else 0} chars)")

            # Check importance range
            if memory.importance < 0.0 or memory.importance > 1.0:
                issues.append(f"importance out of range ({memory.importance})")

            # Check type
            if memory.memory_type not in valid_types:
                issues.append(f"invalid type '{memory.memory_type}'")

            # Check decay category
            if memory.decay_category not in ("permanent", "standard", "ephemeral"):
                issues.append(f"invalid decay_category '{memory.decay_category}'")

            if issues:
                log_warning(
                    f"Episodic memory #{i+1} validation issues: {', '.join(issues)}. "
                    f"Content: '{memory.content[:50] if memory.content else 'EMPTY'}...'"
                )
            else:
                valid_memories.append(memory)
                log_info(
                    f"Validated episodic memory #{i+1}: type={memory.memory_type}, "
                    f"importance={memory.importance:.2f}, decay={memory.decay_category}",
                    prefix="✓"
                )

        if len(valid_memories) < len(memories):
            log_warning(
                f"Filtered out {len(memories) - len(valid_memories)} invalid episodic memories"
            )

        return valid_memories

    def _validate_factual_memories(
        self,
        facts: List[ExtractedFact]
    ) -> List[ExtractedFact]:
        """
        Validate and filter factual memories, logging any issues.

        Returns:
            List of valid facts (invalid ones are logged and removed)
        """
        valid_facts = []
        valid_types = {"fact", "preference"}

        for i, fact in enumerate(facts):
            issues = []

            # Check content
            if not fact.content or len(fact.content.strip()) < 5:
                issues.append(f"content too short ({len(fact.content) if fact.content else 0} chars)")

            # Check importance range
            if fact.importance < 0.0 or fact.importance > 1.0:
                issues.append(f"importance out of range ({fact.importance})")

            # Check type
            if fact.memory_type not in valid_types:
                issues.append(f"invalid type '{fact.memory_type}'")

            # Check decay category
            if fact.decay_category not in ("permanent", "standard"):
                issues.append(f"invalid decay_category '{fact.decay_category}'")

            if issues:
                log_warning(
                    f"Factual memory #{i+1} validation issues: {', '.join(issues)}. "
                    f"Content: '{fact.content[:50] if fact.content else 'EMPTY'}...'"
                )
            else:
                valid_facts.append(fact)
                log_info(
                    f"Validated fact #{i+1}: type={fact.memory_type}, "
                    f"importance={fact.importance:.2f}, decay={fact.decay_category}",
                    prefix="✓"
                )

        if len(valid_facts) < len(facts):
            log_warning(
                f"Filtered out {len(facts) - len(valid_facts)} invalid factual memories"
            )

        return valid_facts

    def _parse_unified_response(
        self,
        response_text: str,
        turns: List[ConversationTurn]
    ) -> Tuple[List[SynthesizedMemory], List[ExtractedFact]]:
        """
        Parse the unified extraction response into separate memory lists.

        Expected format:
        ===EPISODIC===
        MEMORY: [content]
        IMPORTANCE: [HIGH/MEDIUM/LOW]
        TYPE: [type]
        TOPIC: [topic description]

        ===FACTUAL===
        FACT: [content]
        IMPORTANCE: [HIGH/MEDIUM/LOW]
        TYPE: [fact/preference]

        Args:
            response_text: Raw LLM response
            turns: Source turns (for turn ID tracking)

        Returns:
            Tuple of (episodic_memories, factual_memories)
        """
        log_info("Parsing unified extraction response...", prefix="🔍")

        episodic_memories = []
        factual_memories = []
        all_turn_ids = [t.id for t in turns]

        text = response_text.strip()

        # Split into episodic and factual sections
        episodic_section = ""
        factual_section = ""

        if "===EPISODIC===" in text:
            parts = text.split("===EPISODIC===", 1)
            if len(parts) > 1:
                remainder = parts[1]
                if "===FACTUAL===" in remainder:
                    episodic_section, factual_section = remainder.split("===FACTUAL===", 1)
                else:
                    episodic_section = remainder
        elif "===FACTUAL===" in text:
            factual_section = text.split("===FACTUAL===", 1)[1]

        # Strip ===NARRATIVE=== section from factual (it comes after factual)
        if "===NARRATIVE===" in factual_section:
            factual_section = factual_section.split("===NARRATIVE===", 1)[0]

        log_info(f"Episodic section length: {len(episodic_section)} chars", prefix="📊")
        log_info(f"Factual section length: {len(factual_section)} chars", prefix="📊")

        # Parse episodic memories
        if episodic_section.strip() and not self._section_is_none(episodic_section):
            log_info("Parsing episodic section...", prefix="📖")
            episodic_memories = self._parse_episodic_section(episodic_section, all_turn_ids)
            log_info(f"Parsed {len(episodic_memories)} episodic memories", prefix="📖")
        else:
            log_info("Episodic section empty or NONE - no episodic memories", prefix="📖")

        # Parse factual memories
        if factual_section.strip() and not self._section_is_none(factual_section):
            log_info("Parsing factual section...", prefix="📌")
            factual_memories = self._parse_factual_section(factual_section, all_turn_ids)
            log_info(f"Parsed {len(factual_memories)} factual memories", prefix="📌")
        else:
            log_info("Factual section empty or NONE - no factual memories", prefix="📌")

        return episodic_memories, factual_memories

    @staticmethod
    def _section_is_none(section: str) -> bool:
        """True if the section is the NONE sentinel (the model's declared
        "nothing to extract"), judged by its first non-empty line alone —
        real content that merely contains the word "none" must not match."""
        for line in section.strip().splitlines():
            line = line.strip()
            if line:
                return line.upper().rstrip(".") == "NONE"
        return True

    def _parse_episodic_section(
        self,
        section: str,
        turn_ids: List[int]
    ) -> List[SynthesizedMemory]:
        """
        Parse the episodic section of the unified response.

        Args:
            section: The episodic section text
            turn_ids: Source turn IDs

        Returns:
            List of SynthesizedMemory objects
        """
        memories = []
        lines = section.strip().split('\n')

        current_content = None
        current_importance = "MEDIUM"
        current_type = "event"
        current_topic = None
        current_derivation = None

        for line in lines:
            line = line.strip()
            if not line:
                continue

            # Check for MEMORY line
            if line.upper().startswith("MEMORY:"):
                # Save previous memory if exists
                if current_content:
                    importance_value = self._parse_importance_response(current_importance)
                    decay_category = infer_decay_category(current_type, importance_value)
                    memories.append(SynthesizedMemory(
                        content=current_content,
                        importance=importance_value,
                        memory_type=current_type,
                        decay_category=decay_category,
                        source_turn_ids=turn_ids,
                        source_topic=current_topic,
                        derivation=current_derivation
                    ))

                # Start new memory
                current_content = line[7:].strip()  # Remove "MEMORY:" prefix
                current_importance = "MEDIUM"
                current_type = "event"
                current_topic = None
                current_derivation = None

            # Check for DERIVATION line (optional — inferred conclusions only)
            elif line.upper().startswith("DERIVATION:"):
                current_derivation = line[11:].strip() or None

            # Check for IMPORTANCE line
            elif line.upper().startswith("IMPORTANCE:"):
                current_importance = line[11:].strip()

            # Check for TYPE line
            elif line.upper().startswith("TYPE:"):
                type_value = line[5:].strip().lower()
                if type_value in ("fact", "preference", "event", "reflection", "observation"):
                    current_type = type_value

            # Check for TOPIC line
            elif line.upper().startswith("TOPIC:"):
                current_topic = line[6:].strip()

        # Don't forget the last memory
        if current_content:
            importance_value = self._parse_importance_response(current_importance)
            decay_category = infer_decay_category(current_type, importance_value)
            memories.append(SynthesizedMemory(
                content=current_content,
                importance=importance_value,
                memory_type=current_type,
                decay_category=decay_category,
                source_turn_ids=turn_ids,
                source_topic=current_topic,
                derivation=current_derivation
            ))

        return memories

    def _parse_factual_section(
        self,
        section: str,
        turn_ids: List[int]
    ) -> List[ExtractedFact]:
        """
        Parse the factual section of the unified response.

        Args:
            section: The factual section text
            turn_ids: Source turn IDs

        Returns:
            List of ExtractedFact objects
        """
        facts = []
        lines = section.strip().split('\n')

        current_fact = None
        current_importance = "MEDIUM"
        current_type = "fact"
        current_derivation = None

        for line in lines:
            line = line.strip()
            if not line:
                continue

            # Check for FACT line
            if line.upper().startswith("FACT:"):
                # Save previous fact if exists
                if current_fact:
                    importance_value = self._parse_importance_response(current_importance)
                    decay_category = infer_decay_category_factual(current_type, importance_value)
                    facts.append(ExtractedFact(
                        content=current_fact,
                        importance=importance_value,
                        memory_type=current_type,
                        decay_category=decay_category,
                        source_turn_ids=turn_ids,
                        derivation=current_derivation
                    ))

                # Start new fact
                current_fact = line[5:].strip()  # Remove "FACT:" prefix
                current_importance = "MEDIUM"
                current_type = "fact"
                current_derivation = None

            # Check for DERIVATION line (optional — inferred conclusions only)
            elif line.upper().startswith("DERIVATION:"):
                current_derivation = line[11:].strip() or None

            # Check for IMPORTANCE line
            elif line.upper().startswith("IMPORTANCE:"):
                current_importance = line[11:].strip()

            # Check for TYPE line
            elif line.upper().startswith("TYPE:"):
                type_value = line[5:].strip().lower()
                if type_value in ("fact", "preference"):
                    current_type = type_value

        # Don't forget the last fact
        if current_fact:
            importance_value = self._parse_importance_response(current_importance)
            decay_category = infer_decay_category_factual(current_type, importance_value)
            facts.append(ExtractedFact(
                content=current_fact,
                importance=importance_value,
                memory_type=current_type,
                decay_category=decay_category,
                source_turn_ids=turn_ids,
                derivation=current_derivation
            ))

        return facts

    # =========================================================================
    # FORMATTING HELPERS
    # =========================================================================

    def _format_turns_for_synthesis(self, turns: List[ConversationTurn]) -> str:
        """
        Format turns for memory synthesis (sequential numbering).

        For synthesis, we use sequential numbers since the LLM doesn't need
        to reference specific IDs - it just needs to understand the conversation.

        Each user turn is prefixed with the speaker's display name so the
        extractor can attribute facts/episodes to the correct household member
        even when multiple humans participated. Pulse and delegate origins are
        rendered as their structured tag (e.g. "[pulse:reflective]") so they
        don't get conflated with human speakers.

        Args:
            turns: List of conversation turns for a single topic

        Returns:
            Formatted string with [n] Role: content format
        """
        from memory.conversation import _resolve_display_name

        lines = []
        for i, turn in enumerate(turns, 1):
            if turn.role == "user":
                if turn.from_user:
                    name = _resolve_display_name(turn.from_user)
                else:
                    # Untagged user turn: fall back to the configured
                    # default user name.
                    name = USER_NAME
            elif turn.role == "assistant":
                name = AI_NAME
            else:
                # System turns (pulses, etc.). Render the origin tag so the
                # extractor sees this isn't a human speaker.
                name = f"[{turn.from_user}]" if turn.from_user else "[system]"
            # Carry through whisper / private-reply scoping so the synthesizer
            # sees the same "<private to/from X>" tag that lives in the
            # rolling context window. The <privacy> section of the extraction
            # prompt instructs it to write that provenance into the memory
            # text ("Alex told me privately...") so recall-time judgment
            # knows a confidence is a confidence — memories themselves are
            # deliberately not scoped in storage.
            tag = ""
            if turn.visibility:
                other = _resolve_display_name(turn.visibility)
                if turn.role == "user":
                    tag = f"<private from {other}> "
                elif turn.role == "assistant":
                    tag = f"<private to {other}> "
            lines.append(f"[{i}] {name}: {tag}{turn.content}")
        return "\n".join(lines)

    def _get_household_display_names(self) -> str:
        """Return a comma-separated list of human display names for the prompt.

        Pulls from the users table, excluding the 'unknown' fallback (it's not
        a real household member). Falls back to config.USER_NAME if the
        users table isn't populated yet.
        """
        try:
            from core.users import list_users, UNKNOWN_USERNAME
            names = [
                u.display_name for u in list_users()
                if u.username != UNKNOWN_USERNAME
            ]
            if names:
                return ", ".join(names)
        except Exception as e:
            log_warning(f"Could not load users for household roster: {e}")
        return USER_NAME

    # =========================================================================
    # STATISTICS & MONITORING
    # =========================================================================

    def get_stats(self) -> Dict[str, Any]:
        """
        Get extraction statistics for monitoring and debugging.

        Returns:
            Dictionary with extraction metrics
        """
        return {
            "total_episodic_extractions": self._extraction_count,
            "total_factual_extractions": self._factual_extraction_count,
            "total_extractions": self._extraction_count + self._factual_extraction_count,
            "extraction_in_progress": self._extraction_in_progress.is_set(),
            # Windowed extraction settings
            "context_window_size": self.context_window_size,
            "overflow_trigger": self.overflow_trigger,
            "extraction_batch": self.extraction_batch,
            # Episodic settings
            "min_turns_per_topic": self.min_turns_per_topic,
            "max_episodic_per_extraction": self.max_episodic_per_extraction,
            "skip_minor_topics": self.skip_minor_topics,
            "small_batch_threshold": self.small_batch_threshold,
            # Factual settings
            "max_factual_per_extraction": self.max_factual_per_extraction,
            # Shared settings
            "importance_floor": self.importance_floor
        }


# =============================================================================
# GLOBAL INSTANCE MANAGEMENT
# =============================================================================

_extractor: Optional[MemoryExtractor] = None


def get_memory_extractor() -> MemoryExtractor:
    """Get the global memory extractor instance (lazy initialization)."""
    global _extractor
    if _extractor is None:
        _extractor = MemoryExtractor()
    return _extractor


def init_memory_extractor() -> MemoryExtractor:
    """Initialize the global memory extractor (explicit initialization)."""
    global _extractor
    _extractor = MemoryExtractor()
    return _extractor
