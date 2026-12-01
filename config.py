"""
Pattern Project - Configuration
Feature flags, constants, and intervals
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# =============================================================================
# PATHS
# =============================================================================
PROJECT_ROOT = Path(__file__).parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
DATABASE_PATH = DATA_DIR / "pattern.db"
DIAGNOSTIC_LOG_PATH = LOGS_DIR / "diagnostic.log"

# =============================================================================
# VERSION
# =============================================================================
VERSION = "0.1.0"
PROJECT_NAME = "Pattern Project"

# =============================================================================
# USER IDENTITY
# =============================================================================
# The names used when formatting conversations and extracting memories.
# Consistent entity naming gives better semantic memory retrieval. The
# installer sets both; these defaults only apply to an unconfigured install.
USER_NAME = os.getenv("USER_NAME", "User")
AI_NAME = os.getenv("AI_NAME", "The AI in the Harness")

# The web admin's username: full UI access and the owner of the desk. Leave
# unset to treat the first account created as the admin (core.users
# .admin_username resolves it).
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip().lower()

# =============================================================================
# LLM CONFIGURATION
# =============================================================================
# Anthropic (Claude)
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")  # Default/fallback model (Sonnet)
ANTHROPIC_MODEL_CONVERSATION = os.getenv("ANTHROPIC_MODEL_CONVERSATION", "claude-sonnet-4-6")  # User-facing chat (Sonnet)
# Memory extraction. This model rejects sampling params, so the extractor's
# temperature=0.3 is dropped at request build (deliberate).
ANTHROPIC_MODEL_EXTRACTION = os.getenv("ANTHROPIC_MODEL_EXTRACTION", "claude-sonnet-5")
# The reflective pulse's presence pass (phase 3): the one identity-bearing
# call of the night, stored to conversation as the AI's own reflection. The
# pulse's other calls have their own knobs, because each is a different kind
# of work — bridges (ANTHROPIC_MODEL_METACOGNITION), the self-model
# (ANTHROPIC_MODEL_SELF_MODEL), region
# pages (REGION_PAGE_MODEL), cluster naming (CLUSTER_NAMING_MODEL, in the
# delegation section), participant descriptions (PARTICIPANT_DESCRIPTION_MODEL).
# Every model knob in the codebase is catalogued in
# docs/reference/MODEL_CALL_REGISTRY.md; keep it current when adding one.
# Fails over to Opus 5 (ANTHROPIC_MODEL_FAILOVER).
ANTHROPIC_MODEL_OPUS = os.getenv("ANTHROPIC_MODEL_OPUS", "claude-opus-5-5")  # Reflective presence pass (Opus)
# Effort for the presence pass. Reflective prose sits on the flat part of the
# effort curve, and the multi-pass presence loop is where most of the pulse's
# output tokens go, so it does not use the global xhigh. Opus 5.5's API
# default is "medium"; the explicit level holds the pass at high.
REFLECTIVE_PULSE_THINKING_EFFORT = os.getenv("REFLECTIVE_PULSE_THINKING_EFFORT", "high")
# Metacognition phase 1 (bridge memories): fixed-schema tool emission against
# a two-sentence system prompt, a couple of passes. Schema filling, so it does
# not need the presence model.
ANTHROPIC_MODEL_METACOGNITION = os.getenv("ANTHROPIC_MODEL_METACOGNITION", "claude-sonnet-5")
METACOGNITION_THINKING_EFFORT = os.getenv("METACOGNITION_THINKING_EFFORT", "high")
# Metacognition phase 2 (self-model rewrite): the paragraph that sits in every
# prompt as <memory_self_awareness> until the next reflective pulse. It is
# identity-bearing text, not schema filling, and it is written fresh from the
# telemetry each cycle, so it runs on the presence-class model. Opus 5.5's
# API effort default is "medium", so the level is explicit.
ANTHROPIC_MODEL_SELF_MODEL = os.getenv("ANTHROPIC_MODEL_SELF_MODEL", "claude-opus-5-5")
SELF_MODEL_THINKING_EFFORT = os.getenv("SELF_MODEL_THINKING_EFFORT", "high")
# Participant descriptions (every 3rd reflective pulse): one paragraph per
# person in the AI's voice, so it stays on the presence model. Opus 5.5's API
# effort default is "medium", so the level is explicit.
PARTICIPANT_DESCRIPTION_MODEL = os.getenv("PARTICIPANT_DESCRIPTION_MODEL", ANTHROPIC_MODEL_OPUS)
PARTICIPANT_DESCRIPTION_THINKING_EFFORT = os.getenv("PARTICIPANT_DESCRIPTION_THINKING_EFFORT", "high")
ANTHROPIC_MAX_TOKENS = int(os.getenv("ANTHROPIC_MAX_TOKENS", "64000"))
# Per-request timeout. Ordinary turns finish in seconds; the newspaper's
# compose turn writes a whole paper in one response and needs minutes, which
# is what the default is sized for.
ANTHROPIC_REQUEST_TIMEOUT = int(os.getenv("ANTHROPIC_REQUEST_TIMEOUT", "900"))

# USD per million tokens, used by core/cost_ledger.py to estimate per-job cost.
# Estimates, not billing truth: token counts recorded alongside are the ground
# truth; update these when pricing changes. Keys are matched by longest
# prefix, so dated IDs (claude-haiku-4-5-20251001) resolve to their family
# entry and "claude-fable-5-1" beats "claude-fable-5". Models absent here
# record tokens with a NULL usd estimate (Gemini 3.1 Pro Preview is the one
# selectable model without a row).
#
# Anthropic rows are first-party list prices: cache_read = 0.1x input except
# Fable 5.1 (0.025x) and Opus 5.5 (0.05x); cache_write = 1.25x input (5-min
# TTL). Notes on individual rows:
#   - Sonnet 5.5 is priced like Sonnet 5 but has its own row, so a future
#     Sonnet 5 price change does not silently re-price it.
#   - Haiku 5.5 has two rate cards chosen by prompt length (over 100K tokens
#     bills at $0.50 / $2.50). The ledger has no per-request prompt-length
#     view, so the row carries the <=100K card and under-estimates any turn
#     whose prompt crosses 100K tokens.
#   - Gemini 3.8 Flash is at its promotional rate through 2026-12-31 and
#     doubles to $2.70 / $13.50 from 2027-01-01; edit the row then.
#   - Gemini 4 Argon is at its introductory rate, taken from secondary
#     reporting of the launch pricing; confirm it on Google's pricing page.
#     The rate is reported to double to $4 / $20 when the intro period ends.
#   - Gemini cached-token rates are placeholders: cache_read at 0.1x input,
#     cache_write at the plain input rate (implicit caching has no write
#     premium). Confirm before leaning on them.
MODEL_PRICES = {
    "claude-fable-5-1": {"in": 10.0, "out": 50.0, "cache_read": 0.25, "cache_write": 12.5},
    "claude-fable-5":   {"in": 10.0, "out": 50.0, "cache_read": 1.0,  "cache_write": 12.5},
    "claude-opus-5-5":  {"in": 4.0,  "out": 20.0, "cache_read": 0.2,  "cache_write": 5.0},
    "claude-opus-5":    {"in": 5.0,  "out": 25.0, "cache_read": 0.5,  "cache_write": 6.25},
    "claude-opus-4":    {"in": 5.0,  "out": 25.0, "cache_read": 0.5,  "cache_write": 6.25},
    "claude-sonnet-5-5": {"in": 2.0, "out": 10.0, "cache_read": 0.2,  "cache_write": 2.5},
    "claude-sonnet-5":  {"in": 2.0,  "out": 10.0, "cache_read": 0.2,  "cache_write": 2.5},
    "claude-sonnet-4":  {"in": 3.0,  "out": 15.0, "cache_read": 0.3,  "cache_write": 3.75},
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "cache_read": 0.01, "cache_write": 0.125},
    "claude-haiku-4-5": {"in": 1.0,  "out": 5.0,  "cache_read": 0.1,  "cache_write": 1.25},
    "gemini-3.8-flash": {"in": 1.35, "out": 6.75,  "cache_read": 0.135, "cache_write": 1.35},
    "gemini-4-argon":   {"in": 2.0,  "out": 10.0,  "cache_read": 0.10,  "cache_write": 2.0},
    "gemini-4-hydrogen": {"in": 1.50, "out": 7.50, "cache_read": 0.075, "cache_write": 1.50},
    "gemini-4-neon":    {"in": 3.0,  "out": 15.0,  "cache_read": 0.15,  "cache_write": 3.0},
}

# Models offered in the web UI dropdowns for conversation and action-pulse
# selection. This is the single source of truth for the front-end model lists;
# each model's available effort levels are derived from the per-model capability
# table in llm/anthropic_client.py and sent to the UI in the 'state' payload.
# (Reflective pulses are NOT user-selectable — they always run on Opus.)
#
# The same rows are also what the AI is told about the model answering a turn
# (llm.router.answering_model_facts -> the <temporal_context> block), so a
# model's facts live in one place for the UI and for the model. Two optional fields
# serve that second reader:
#   training_cutoff   "YYYY-MM", the provider's published training-data cutoff.
#                     None = not on record; the AI is told exactly that rather
#                     than a guess. A date it believes and that is wrong is
#                     worse than no date, so fill a row only from the
#                     provider's own page.
#   reliable_cutoff   "YYYY-MM", only where the provider publishes an EARLIER
#                     date through which knowledge is dependable. Omitted when
#                     it equals training_cutoff.
# Sources: the Claude rows come from the "Training data cutoff" and "Reliable
# knowledge cutoff" on each model's page under
# platform.claude.com/docs/en/models/<model>/overview; the Gemini rows from
# Google's published knowledge cutoffs. Check both when adding a row.
#   - Gemini 3.8 Flash: March 2026 "in most areas", with some domains only
#     through January 2025, entered as reliable_cutoff.
#   - Gemini 4 Hydrogen and Neon: March 2026. Google notes some domains may
#     be less current but gives no date, so there is no reliable_cutoff.
#   - Gemini 4 Argon: Google has not published a cutoff, so None is the true
#     value, not a gap to fill.
SELECTABLE_MODELS = [
    {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "training_cutoff": "2026-06"},
    {"id": "claude-sonnet-5", "label": "Sonnet 5", "training_cutoff": "2026-01"},
    {"id": "claude-sonnet-4-6", "label": "Sonnet 4.6", "training_cutoff": "2026-01",
     "reliable_cutoff": "2025-08"},
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "training_cutoff": "2026-06"},
    {"id": "claude-fable-5-1", "label": "Fable 5.1", "training_cutoff": "2026-06"},
    {"id": "claude-opus-5-5", "label": "Opus 5.5", "training_cutoff": "2026-06"},
    {"id": "claude-opus-5", "label": "Opus 5", "training_cutoff": "2026-05"},
    {"id": "claude-opus-4-8", "label": "Opus 4.8", "training_cutoff": "2026-01"},
    {"id": "claude-opus-4-7", "label": "Opus 4.7", "training_cutoff": "2026-01"},
    {"id": "claude-opus-4-6", "label": "Opus 4.6", "training_cutoff": "2025-08",
     "reliable_cutoff": "2025-05"},
    # Google Gemini (secondary provider). Provider is inferred from the `gemini-`
    # ID prefix; selecting one routes to llm/gemini_client.py and requires
    # GEMINI_API_KEY. Labels are provider-prefixed so the two providers are
    # distinguishable in the flat dropdown.
    #
    # No Pro tier is callable under a bare ID on the standard API (3.1 Pro
    # only as `-preview`). The explicit preview ID is pinned rather than the
    # floating `gemini-pro-latest` alias so model behaviour cannot shift
    # silently. If Google retires an ID, not_found is failover-eligible
    # (GEMINI_MODEL_FAILOVER), so a wrong or retired ID costs a notice and a
    # different tier rather than a dead turn.
    #
    # Gemini 4 Argon supports thinking levels low / medium (its default) /
    # high; "minimal" and thinking_budget are not supported on it.
    #
    # Gemini 4 Hydrogen is the fast, cost-efficient Gemini 4 tier. Its
    # thinking ladder is low / medium / high (its default) / xhigh; xhigh is
    # Hydrogen-only, and "minimal" and thinking_budget are not supported.
    #
    # `scripts/check_gemini.py --list-models` and `--probe-thinking` show what
    # your own key can call.
    {"id": "gemini-4-argon", "label": "Gemini 4 Argon", "training_cutoff": None},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "training_cutoff": "2026-03"},
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "training_cutoff": "2026-03"},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "training_cutoff": "2026-03",
     "reliable_cutoff": "2025-01"},
    {"id": "gemini-3.1-pro-preview", "label": "Gemini 3.1 Pro (Preview)",
     "training_cutoff": "2025-01"},
]

# Extended Thinking
# Claude uses a private scratchpad to reason before responding.
# Improves quality for complex reasoning tasks but uses more output tokens.
#
# Opus 5, Opus 4.8, Opus 4.7, Opus 4.6, and Sonnet 4.6 use ADAPTIVE thinking (model decides how much to think).
# On Opus 4.7+, adaptive is the ONLY supported thinking mode; manual budget_tokens is rejected.
# On Opus 5, thinking is additionally ON BY DEFAULT (omitting the param runs adaptive).
# On Opus 5.5, thinking is ALWAYS ON: {"type": "disabled"} and budget_tokens both
# 400 at every effort level, so effort is the only dial (its API default is
# "medium", one below Opus 5's "high" — we always send an explicit level).
# On Sonnet 5.5, {"type": "disabled"} and budget_tokens also 400; the lowest
# setting is {"type": "between_tools"} (Sonnet 5.5 only, effort <= high, no
# other thinking fields). We never send either — omitting `thinking` runs
# adaptive. Its API effort default stays "high", but the levels are
# recalibrated, so a level does not produce the same thinking as on Sonnet 5.
# Effort level guides how aggressively the model thinks:
#   "low"    - Skips thinking for simple tasks
#   "medium" - Moderate thinking, may skip for trivial queries
#   "high"   - Always thinks with deep reasoning
#   "xhigh"  - Extended exploration, recommended for coding/agentic (Opus 4.7+ only)
#   "max"    - No constraints on thinking depth
#
# This is now the DEFAULT/fallback effort. Conversation and action pulses carry
# their own per-use-case effort (user-tunable; see core/user_settings.py), and
# fall back to this value when unset. Every fixed-model background task names
# its own level (REFLECTIVE_PULSE_THINKING_EFFORT, METACOGNITION_THINKING_EFFORT,
# MEMORY_EXTRACTION_THINKING_EFFORT, REGION_PAGE_THINKING_EFFORT, ...); only the
# browser delegate still falls through to this value. Unsupported levels are
# clamped per-model in llm/anthropic_client.py (e.g. xhigh -> high on Sonnet 4.6).
ANTHROPIC_THINKING_EFFORT = "xhigh"                 # Default effort for adaptive thinking
# Thinking is always on: effort is the dial, and there is no on/off flag.

# Thinking content visibility in responses (Opus 4.7+).
# "omitted"    - Thinking blocks stream with empty content; signature preserved (default on Opus 4.7+)
# "summarized" - Summarized thinking text is returned (default on Opus 4.6 / Sonnet 4.6)
# Only applied on models that support it; ignored elsewhere.
ANTHROPIC_THINKING_DISPLAY = "omitted"

# Routing
LLM_PRIMARY_PROVIDER = "anthropic"

# API Retry & Failover
# Layer 0: the HTTP client itself. Connect fails fast (a dead network should
# not take minutes to notice); read allows a full extended-thinking
# generation — non-streaming tool rounds routinely run past two minutes, and
# a read timeout abandons a request the API is still serving (and billing).
# The SDK's own hidden retry layer is disabled at the construction site
# (max_retries=0): every visible retry above it multiplies by any invisible
# retries below it, and a short read cap times both layers of attempts adds
# up to replies that take many minutes.
API_CONNECT_TIMEOUT = 10.0                    # seconds to establish the connection
API_READ_TIMEOUT = 600.0                      # seconds for a response to complete

# Layer 1: Automatic retry for transient errors (500, 502, 503, connection
# drops). Read timeouts are deliberately NOT in this set: a request that
# outlived API_READ_TIMEOUT was still generating when we hung up, so an
# identical re-run burns the same wall clock and tokens again — those fail
# over to the alternate model immediately instead (Layer 2).
API_RETRY_MAX_ATTEMPTS = 3                    # Max retries for transient API errors
API_RETRY_INITIAL_DELAY = 1.0                 # Initial backoff delay in seconds
API_RETRY_BACKOFF_MULTIPLIER = 2.0            # Exponential backoff multiplier

# Stream inactivity timeout: abort streaming if no meaningful content
# (text, thinking, or tool calls) arrives within this many seconds.
# Protects against hung connections where keepalive pings mask a stalled server.
STREAM_INACTIVITY_TIMEOUT = 360                # seconds (0 = disabled)

# Layer 2: Model failover on overload/rate limit
# Maps each model to its fallback. When primary model is overloaded or rate-limited,
# the system automatically retries with the alternate model.
ANTHROPIC_MODEL_FAILOVER = {
    "claude-fable-5-1": "claude-opus-4-8",
    "claude-fable-5": "claude-opus-4-8",
    # Opus 5 draws from its own rate-limit bucket (separate from the combined
    # Opus 4.x pool), so falling back to Opus 4.8 keeps the same tier while
    # switching to unshared capacity. Opus 4.8 is also Anthropic's recommended
    # fallback for Opus 5 safety-classifier refusals.
    "claude-opus-5": "claude-opus-4-8",
    # Opus 5.5 has its own rate-limit pool (separate from Opus 5's), so Opus 5
    # is a same-tier fallback on unshared capacity. Opus 5 cannot read Opus
    # 5.5's thinking blocks — it drops them silently (unbilled) and continues.
    "claude-opus-5-5": "claude-opus-5",
    "claude-opus-4-8": "claude-sonnet-5",
    "claude-opus-4-7": "claude-sonnet-4-6",
    "claude-opus-4-6": "claude-sonnet-4-6",
    # Sonnet 5.5 has its own rate-limit pool (separate from Sonnet 5's and the
    # combined Sonnet 4.x pool), so Sonnet 5 is a same-tier fallback on
    # unshared capacity at the same price. No other model reads Sonnet 5.5's
    # thinking blocks — Sonnet 5 drops them silently (unbilled) and continues.
    "claude-sonnet-5-5": "claude-sonnet-5",
    "claude-sonnet-5": "claude-opus-4-8",
    "claude-sonnet-4-6": "claude-opus-4-8",
    # Haiku 5.5 has its own rate-limit row. Sonnet 5.5 is the fallback rather
    # than Haiku 4.5: it is one of the two models documented to read Haiku
    # 5.5's thinking blocks (the other is Opus 5.5), so a mid-turn failover
    # keeps the reasoning, and it shares the same request shape (adaptive
    # thinking, effort ladder, no sampling params) where Haiku 4.5 needs
    # budget_tokens and rejects effort. The price jump (20× list) only applies
    # for the duration of the overload.
    "claude-haiku-5-5": "claude-sonnet-5-5",
}

# Layer 3: Deferred retry when all models unavailable
API_DEFERRED_RETRY_DELAY = 1200               # 20 minutes in seconds

# -----------------------------------------------------------------------------
# Google Gemini (secondary provider, user-selectable from the UI dropdown)
# -----------------------------------------------------------------------------
# Gemini models are selectable per-conversation alongside Claude. The provider
# a model belongs to is inferred from its ID prefix (`gemini-*`) by
# llm.router.provider_for_model — there is no separate provider switch.
#
# Only models that are GENERALLY AVAILABLE on the standard Gemini API belong in
# the UI list (see SELECTABLE_MODELS). Gemini 3.5 Pro is preview/Vertex-only
# and is intentionally omitted until it reaches GA, at which point it is a
# one-line addition here + in SELECTABLE_MODELS.
#
# NOTE: `gemini-3.1-pro` bare is NOT callable — only the `-preview` suffix is
# (see SELECTABLE_MODELS note). `scripts/check_gemini.py --list-models`
# re-checks the IDs against your key.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")        # Default/fallback Gemini model
GEMINI_MODEL_FLASH = os.getenv("GEMINI_MODEL_FLASH", "gemini-3.8-flash")  # Fast/cheap tier
GEMINI_MODEL_PRO = os.getenv("GEMINI_MODEL_PRO", "gemini-3.1-pro-preview")  # Heavy-reasoning tier
GEMINI_MAX_TOKENS = int(os.getenv("GEMINI_MAX_TOKENS", "64000"))

# Within-provider failover for Gemini models (mirrors ANTHROPIC_MODEL_FAILOVER).
# Pro -> Flash keeps the system answering (cheaper/faster) if Pro is unavailable;
# Flash -> Pro is the reverse escape hatch. Argon -> Pro keeps a heavy-reasoning
# selection on the heavy tier (and Pro's own failover carries it on to Flash if
# both are down). Nothing fails over TO Argon: it is the priciest Gemini row.
# Hydrogen -> Flash keeps a fast/cheap selection on the fast/cheap tier (Flash
# is the model Google's migration table maps to Hydrogen, at a near-identical
# price); an "xhigh" effort re-clamps to Flash's default on the way. Nothing
# fails over TO Hydrogen: its ladder has not been probed (see
# _GEMINI_CAPS in llm/gemini_client.py).
# Neon -> Pro keeps a complex-reasoning selection on the heavy tier, on a
# target whose ladder is probed (Pro's own failover carries it on to Flash);
# an "xhigh" effort re-clamps to Pro's default on the way. Nothing fails over
# TO Neon: no row has been pointed at it, and at $3 / $15 it costs more
# than Argon, Hydrogen or Flash.
# Failover never crosses providers.
GEMINI_MODEL_FAILOVER = {
    "gemini-4-argon": "gemini-3.1-pro-preview",
    "gemini-4-hydrogen": "gemini-3.8-flash",
    "gemini-4-neon": "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview": "gemini-3.8-flash",
    "gemini-3.8-flash": "gemini-3.1-pro-preview",
}

# Prompt Caching
# Caches stable portions of the system prompt to reduce input token cost (~90%
# on cache hits) and time-to-first-token latency (~85% reduction).
# The system prompt is split at a delimiter into stable (cached) and dynamic
# portions. Only content before the delimiter is marked with cache_control.
# Minimum cacheable tokens: 512 (Opus 5.5 / Opus 5 / Sonnet 5.5 / Haiku 5.5),
# 1024 (Opus 4.8 / Sonnet 5 / Sonnet 4.6), 2048 (Opus 4.7), 4096 (Opus 4.6 / Haiku 4.5).
# Prompts below the minimum are processed normally without caching.
PROMPT_CACHE_ENABLED = os.getenv("PROMPT_CACHE_ENABLED", "true").lower() == "true"
PROMPT_CACHE_BREAKPOINT = "<!-- cache-breakpoint -->"  # Delimiter between stable/dynamic content
PROMPT_CACHE_STABLE_PRIORITY = 10  # Cache blocks with priority <= this (base prompt + core memory)
PROMPT_CACHE_SEMISTABLE_PRIORITY = 28  # Second cache tier (after intentions, before temporal context)

# Gemini explicit context caching.
# Conversation turns ONLY: the router passes cache=True for TaskType.CONVERSATION
# and nothing else (pulses, delegation, extraction, voice stay uncached). The
# whole stable prefix — system instruction incl. the web-tools notice, function
# declarations, and google_search + tool_config when grounding is on — lives in
# ONE cachedContents object; a request that references it carries none of those
# itself (the API 400s otherwise). The minimum cacheable size is 1024 tokens
# (`scripts/check_gemini.py --probe-cache` exercises the path against your
# key). Lifecycle is a hint, not state: fixed TTL, no refresh, recreate on
# expiry; any failure falls back to the uncached request (llm/gemini_cache.py).
# Kill switch: GEMINI_EXPLICIT_CACHE_ENABLED=false restores the uncached path
# with no code change; PROMPT_CACHE_ENABLED=false turns it off too (one master
# switch).
GEMINI_EXPLICIT_CACHE_ENABLED = os.getenv("GEMINI_EXPLICIT_CACHE_ENABLED", "true").lower() == "true"
GEMINI_EXPLICIT_CACHE_TTL_SECONDS = int(os.getenv("GEMINI_EXPLICIT_CACHE_TTL_SECONDS", "3600"))

# Tool search emulation on the Gemini path (llm/tool_search_emulation.py).
# Gemini has no native tool search, so with this on the request declares the
# same resident core the Anthropic path keeps plus one client-implemented
# `tool_search` function; deferred tools are found by it and declared for the
# rest of the set. Off = every tool declared on every request (roughly 20K
# tokens of schema in front of the model).
GEMINI_TOOL_SEARCH_EMULATION_ENABLED = (
    os.getenv("GEMINI_TOOL_SEARCH_EMULATION_ENABLED", "true").lower() == "true")

# =============================================================================
# DATABASE CONFIGURATION
# =============================================================================
DB_BUSY_TIMEOUT_MS = 10000
DB_MAX_RETRIES = 5
DB_RETRY_INITIAL_DELAY = 0.1
DB_RETRY_BACKOFF_MULTIPLIER = 2.0

# =============================================================================
# EMBEDDING CONFIGURATION
# =============================================================================
EMBEDDING_MODEL = "all-MiniLM-L6-v2"
EMBEDDING_DIMENSIONS = 384

# =============================================================================
# MEMORY CONFIGURATION
# =============================================================================
# Freshness decay rates are configured per-category in the Decay Category
# Configuration section below (DECAY_HALF_LIFE_STANDARD, DECAY_HALF_LIFE_EPHEMERAL).

# -----------------------------------------------------------------------------
# Context Window & Extraction (Windowed System)
# -----------------------------------------------------------------------------
# The context window holds recent conversation turns for the LLM prompt.
# When the window exceeds its limit, oldest turns are extracted to memory
# and removed from the active context.
#
# Flow: Context Window (30) → Overflow (40) → Extract oldest 10 → Back to 30
# The context window spans sessions for AI continuity.
CONTEXT_WINDOW_SIZE = 30           # Target turns to keep in active context
CONTEXT_OVERFLOW_TRIGGER = 40      # Extract when context reaches this size
CONTEXT_EXTRACTION_BATCH = 10      # Turns to extract per overflow (40 - 30 = 10)

# -----------------------------------------------------------------------------
# Dual-Track Retrieval Settings
# -----------------------------------------------------------------------------
# Memories are extracted in two categories:
#   - Episodic: Narrative memories about what happened ("We discussed X")
#   - Factual: Concrete facts extracted from conversation ("Alex is 45")
#
# Retrieval queries both categories separately to ensure balanced results.
MEMORY_MAX_EPISODIC_PER_QUERY = 5   # Max episodic memories to retrieve
MEMORY_MAX_FACTUAL_PER_QUERY = 5    # Max factual memories to retrieve
MEMORY_RELEVANCE_FLOOR = 0.35       # Minimum combined score to include (filters noise)

# Used for tool-based search without a category filter.
MEMORY_MAX_PER_QUERY = 10  # Room for both categories

# -----------------------------------------------------------------------------
# Retrieval Deduplication
# -----------------------------------------------------------------------------
# When retrieving memories, records of the same statement are collapsed to
# one. The survivor is the record with the newest state (content_changed_at),
# not the highest-scored one: when formation-time supersede missed a revision,
# the stale record often scores higher. Rule: resolve_state_conflicts in
# memory/dedup.py, shared by recall, the explore tool and the roster writer.
MEMORY_DEDUP_ENABLED = True
MEMORY_DEDUP_THRESHOLD = 0.85      # Embedding similarity threshold for "same statement"

# -----------------------------------------------------------------------------
# Formation-Time Deduplication
# -----------------------------------------------------------------------------
# When a memory is FORMED (VectorStore.add_memory), it is checked against
# existing memories of the same category so the store doesn't accumulate
# duplicates in the first place. Policy lives in memory/dedup.py:
#
#   factual:  sim >= EXACT threshold  -> refresh existing (same statement)
#             sim >= DEDUP threshold  -> supersede in place (same fact,
#                                        revised state — newest content wins)
#   episodic: sim >= EPISODIC threshold -> refresh existing ("happened again")
#
# Meta-source memories (metacognition bridges/observations) and visual
# memories are exempt: they always insert and are never dedup targets.
MEMORY_FORMATION_DEDUP_ENABLED = True
MEMORY_DEDUP_EXACT_THRESHOLD = 0.95     # Same statement — refresh, keep existing content
MEMORY_DEDUP_THRESHOLD_EPISODIC = 0.92  # Episodic near-duplicate — refresh existing
# (Factual supersede band reuses MEMORY_DEDUP_THRESHOLD above as its floor.)

# Temporal Cluster Threshold
# Memories with similarity >= this threshold (but below DEDUP_THRESHOLD) are
# considered "same topic, different state" and reordered so the newest state
# ranks first within the cluster. This prevents stale status memories (e.g.,
# "migration pending") from outranking newer corrections (e.g., "migration
# complete") due to higher scores. "Newest" is content_changed_at, which a
# refresh never moves; source_timestamp would let a repeated stale statement
# pass for the newer one.
MEMORY_CLUSTER_THRESHOLD = 0.75

# -----------------------------------------------------------------------------
# Narrative Scene Clustering
# -----------------------------------------------------------------------------
# After retrieval, if multiple memories share the same extraction batch_id,
# they are grouped into a "scene" — presented together under the narrative
# sentence from that batch. This reduces interpretive load on the reasoning
# model by pre-assembling related memories into coherent episodes.
#
# SCENE_CLUSTER_MIN_COUNT: Absolute minimum number of memories from the same
# extraction batch that must appear in retrieval results for those memories
# to be grouped into a scene. An absolute count (rather than a ratio of total
# retrieved) is used because a single extraction batch can only produce a
# bounded number of memories — a ratio-based threshold becomes unreachable
# when long prompts inflate the retrieval count.
SCENE_CLUSTER_MIN_COUNT = 2
# SCENE_MAX_PER_TURN: Maximum scenes per retrieval turn, or None for no cap.
# When set, the cluster pass selects the most convergent batches first and
# stops at this count. None allows every qualifying batch to form a scene.
SCENE_MAX_PER_TURN = None

# -----------------------------------------------------------------------------
# Cluster Analysis (Dev Tool)
# -----------------------------------------------------------------------------
# UMAP + HDBSCAN analysis of the embedding space, surfaced in the dev panel.
# These parameters are tuneable without code changes.
#
# UMAP: n_neighbors controls local vs global emphasis.
#   Low (5-10) = fine-grained local neighborhoods.
#   High (30-50) = macro-topology view.
CLUSTER_UMAP_N_NEIGHBORS = 30
CLUSTER_UMAP_MIN_DIST = 0.1

# Dimensionality reduction before HDBSCAN. Density-based clustering degrades
# in the raw 384-dim space as the corpus grows: one person's memories share
# vocabulary and drift continuously between topics, so density-connectivity
# chains everything into a single giant cluster. Clustering on a UMAP
# reduction (min_dist=0, moderate dimensionality) amplifies the density gaps
# between topics and restores structure. Set to 0 to cluster the raw
# embeddings. The 2D projection above remains viz-only.
CLUSTER_REDUCE_DIMENSIONS = 10

# n_neighbors for the clustering reduction (separate from the 2D viz above).
# Smaller = more local manifold = finer subtopic separation; larger = macro
# themes. Granularity is discovered on this manifold but validated in the
# original embedding space: per-cluster silhouette (dev table) is computed
# on the raw 384-dim cosine space, so over-split manifold artifacts surface
# as near-zero/negative silhouette there.
CLUSTER_REDUCE_N_NEIGHBORS = 15

# HDBSCAN: min_cluster_size is the minimum group size to form a cluster.
#   Points in groups smaller than this are labeled noise (-1).
#   min_samples controls how conservative the density estimate is: larger
#   values cut the sparse "bridge" points that chain topics together.
# Sized for a corpus of thousands; smaller values give hundreds of
# micro-clusters on a small corpus and collapse once the space densifies.
CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE = 10
CLUSTER_HDBSCAN_MIN_SAMPLES = 5

# How clusters are cut from HDBSCAN's density hierarchy:
#   "eom"  = excess of mass — stable, well-supported clusters (default).
#   "leaf" = finest-grained leaves — maximum topic specificity, at the cost
#            of a much larger noise fraction (points between leaves are
#            demoted to -1). Flip to "leaf" to explore micro-topics.
CLUSTER_HDBSCAN_SELECTION_METHOD = "eom"

# Centroid matching: minimum cosine similarity to consider two centroids
# as the "same" cluster across consecutive batch boundaries.
CLUSTER_CENTROID_MATCH_FLOOR = 0.5

# Minimum number of memories required for meaningful analysis.
CLUSTER_MIN_MEMORIES = 15

# Maximum noise samples to display in the dev page.
CLUSTER_MAX_NOISE_SAMPLES = 20

# Maximum number of cumulative re-clustering steps for centroid persistence.
# Each step runs HDBSCAN on the full corpus up to that batch boundary.
# Steps re-cluster in the shared reduced space (cheap); the cap mainly
# bounds worst-case time when CLUSTER_REDUCE_DIMENSIONS=0 falls back to
# raw 384-dim clustering (seconds per step on a small VPS). Batches are
# sampled evenly across the timeline.
CLUSTER_MAX_PERSISTENCE_STEPS = 10

# Number of cluster snapshots (centroids + per-memory labels) retained in
# SQLite. One snapshot is written per reflective pulse; only the latest is
# read for real-time retrieval, but history lets cluster drift be read from
# storage instead of recomputed.
#
# Sized for the question the history exists to answer. Drift has to be
# measured against a FIXED reference: consecutive snapshots barely differ,
# because each pulse adds only a small fraction of the corpus, so the window
# must be long enough that the reference from before an ingestion change has
# not rolled off by the time the change is legible. Forty covers about six
# weeks at the default daily reflective pulse (a quarter at three pulses a
# week), at a few hundred KB per snapshot.
CLUSTER_SNAPSHOT_KEEP = 40

# Region naming: after each snapshot, the AI names its cluster regions
# ("home repairs") so topology surfaces can present named places instead
# of bare label integers. Names inherit across snapshots by centroid matching
# (free); one LLM call covers whatever didn't inherit — all clusters on the
# first run, then only genuinely new regions. Presentation metadata only:
# retrieval scoring never reads names, and an unnamed snapshot is fully
# functional.
# The naming model (Gemini Flash / Haiku) and its task-scoped failover live
# with the other cheap-model knobs: CLUSTER_NAMING_MODEL in the delegation
# section below.
CLUSTER_NAMING_ENABLED = os.getenv("CLUSTER_NAMING_ENABLED", "true").lower() == "true"

# -----------------------------------------------------------------------------
# Region Pages (broad-topic knowledge retrieval)
# -----------------------------------------------------------------------------
# At each reflective pulse, every region that took on memories recently gets
# a one-line description of what it IS and a one-page write-up of what has
# been going on in it — drawn from its recent memories, the narrative entries
# their batches produced, and the document touches stamped with the same
# batches. At query time the turn is matched against region centroids and the
# winning region's page is injected as explicitly tangential material.
# Written at reflection, never at retrieval. See engine/region_pages.py.
#
# DEFAULT OFF: the writer adds a REGION_PAGE_MODEL call to every reflective
# pulse, and that cost should be taken on deliberately. Generate pages by
# hand first — `python scripts/preview_region_pages.py --region NAME --live`
# needs neither this flag nor a pulse — read what comes back, and turn this
# on once the pages are worth paying for on a schedule.
REGION_PAGE_ENABLED = os.getenv("REGION_PAGE_ENABLED", "false").lower() == "true"

# DEFAULT OFF, the SEAM_INJECTION_ENABLED posture: nothing reaches the AI's
# prompt until the block itself has been judged. Independent of the writer
# flag above — pages can accumulate for a while before any of them is
# delivered. What this one gates is delivery, not whether the material
# exists.
REGION_PAGE_INJECTION_ENABLED = os.getenv(
    "REGION_PAGE_INJECTION_ENABLED", "false").lower() == "true"

# Writer model. A page is a synthesis of a region's recent material, not the
# AI speaking as itself, and it is the largest single request of the pulse,
# so it runs on the cheaper tier. REGION_PAGE_MODEL=claude-opus-5 moves it
# up; the effort knob applies to either model. The call sends thinking
# explicitly so the effort actually reaches the API.
REGION_PAGE_MODEL = os.getenv("REGION_PAGE_MODEL", "claude-sonnet-5")
REGION_PAGE_THINKING_EFFORT = os.getenv("REGION_PAGE_THINKING_EFFORT", "high")

# Working-data window: how far back the writer looks when composing a page.
# This is ALSO the activity gate — a region with no memories in the window
# has no working data, so no recent part is written for it and it keeps only
# its standing part. No separate "took on new memories" bookkeeping exists
# or is needed. 14 days is wide enough that a region touched once still has
# company in its page, narrow enough that "recently" means something.
REGION_PAGE_WINDOW_DAYS = 14

# NOTE: there is no read-time TTL. Pages are read from the current snapshot
# only (engine/cluster_store.get_region_page).
#
# A page has two parts with different lifespans. The RECENT part is written
# from the window above and exists only while the region is active. The
# STANDING part is the settled shape of the topic, written to be read months
# later, and is copied onto each new snapshot's row for a region that has
# gone quiet (cluster_store.carry_forward_pages). A quiet region therefore
# keeps a standing part and has no recent one.

# Memories shown to the writer when a region has no standing part yet, spread
# evenly across the region's history before the window. Without them a first standing
# paragraph would be written from the window alone, and a region that caught
# one stray memory this fortnight would be described by it. Once a standing
# part exists the writer is shown that to revise, not the sample. A guess:
# read the output with scripts/preview_region_pages.py --live before trusting.
REGION_PAGE_STANDING_SAMPLE = 8

# Regions with no standing part and nothing in the window that are offered to
# the writer per pulse, largest first, to be given a description and a
# standing part. This is how a region born quiet gets one. 0 disables it:
# such a region then stays dark until it next takes on a memory.
REGION_PAGE_STANDING_BACKFILL_PER_PULSE = int(
    os.getenv("REGION_PAGE_STANDING_BACKFILL_PER_PULSE", "25"))

# Minimum similarity between a region's centroid now and its centroid when its
# standing part was WRITTEN for that standing part to be carried forward.
# Measured from the writing, not from the previous snapshot:
# CLUSTER_CENTROID_MATCH_FLOOR (0.5) is a per-step bound, and a region can
# pass it at every step while ending up about something else. Below this the
# region gets nothing copied and is rewritten by the backfill above.
# A guess, deliberately stricter than the per-step floor. Calibrate with
# scripts/preview_region_pages.py --drift over the retained snapshots.
REGION_PAGE_CARRY_FLOOR = 0.70

# Minimum query->centroid similarity for a region to be nominated at read
# time. Deliberately NOT inherited from SEAM_QUERY_SNAP_FLOOR (0.25): there a
# loose vote costs one interrogated pair which the inter-centroid gate
# usually refuses anyway. Here there is no second gate, and a loose vote
# costs a full page of confident prose about the wrong topic.
#
# The default sits above what off-topic turns score against their best
# region and below what conversational on-topic sentences score. Real speech
# carries padding that dilutes the embedding, so the floor must admit
# sentences, not just keywords. The criterion is association, not aboutness
# ("would a person holding this knowledge have it come to mind"), and the
# block's framing, not this number, absorbs the genuinely tangential fire.
# The near-miss log (NEAR_MISS_STRENGTH) records what falls just below the
# bar, which is the data to recalibrate against on your own store.
REGION_PAGE_SNAP_FLOOR = 0.30

# The second nomination probe: the query matched against the region's own
# DESCRIPTION, not its centroid. They answer different questions and fail
# differently. A centroid follows the members and is always honest about what
# a region currently contains, but it is a mean, so it says nothing about how
# a person would refer to the topic. A name is inherited across snapshots and
# can end up naming what a region used to be. The description is rewritten
# from current material every time a page is, so it is the one label that
# cannot go stale while the page is fresh.
#
# SEPARATE FLOOR, deliberately. These two similarities are not on the same
# scale: a centroid is the mean of many vectors and sits closer to the middle
# of the space, which compresses its similarity to anything, while a
# description is a short piece of natural language — the same kind of object
# as the query — and scores higher against the same text. A shared floor
# would let a lukewarm description match outrank a strong centroid one every
# time. Nomination therefore ranks by similarity as a MULTIPLE of the
# source's own floor, so the two compete on how far past their own bar they
# reach rather than on raw numbers.
#
# A starting value. Calibrate the same way:
# scripts/preview_region_pages.py --query "..." prints both sources.
REGION_PAGE_DESC_FLOOR = 0.50

# Pages that may fire on one turn. The unit is the PROBE, not a leaderboard:
# each sentence of the turn (plus the whole turn as a coarse probe) nominates
# its own winning region, winners are deduped, dark regions (no page this
# snapshot) yield their slot, and up to this many surviving pages are
# delivered in one block. Single-topic turns collapse to one page by dedup —
# every probe agrees — so this cap only engages when the turn itself is
# multi-topic. Top-N of a merged leaderboard is not used because it fires N
# takes on ONE topic and crowds out the turn's other subjects.
REGION_PAGE_MAX_PER_TURN = 3

# Conversation turns a page stays in the prompt AFTER the turn that fired it,
# whether or not those turns nominate it: 2 means three turns in all. A topic
# outlives the sentence that raised it, and short follow-ups score nowhere
# near REGION_PAGE_SNAP_FLOOR, so without this the page vanishes exactly as
# the conversation settles into its subject. Nominated again while held, the
# page appears once and the count restarts. Held pages do not count against
# REGION_PAGE_MAX_PER_TURN. 0 turns the hold off. Pulses do not tick the
# count. Session state on the source, nothing persisted
# (prompt_builder/sources/region_page.py, get_context).
REGION_PAGE_HOLD_TURNS = 2

# Cap on memories fed to the writer per region. Over a 14-day window most
# regions come in well under this; the cap bounds the
# worst case rather than doing routine selection, which is why there is no
# ranking beyond recency.
REGION_PAGE_MAX_MEMORIES = 40

# Regions per writer call. Output, thinking included, shares one response's
# max_tokens (ANTHROPIC_MAX_TOKENS, 64000): an active region writes ~500
# tokens of text and a standing-only one ~250, and high-effort thinking on top
# scales with the batch. Too many regions in one call truncates the output;
# 20 keeps a batch's text near 10k tokens. A batch that still hits the limit
# is logged by name.
REGION_PAGE_BATCH_SIZE = int(os.getenv("REGION_PAGE_BATCH_SIZE", "20"))

# Cap on document touches named in one page. Metadata only (path, title,
# touch kind, date) — file CONTENT never reaches a page, which speaks in
# memory voice (Rule 2, memory/document_registry.py).
REGION_PAGE_MAX_FILES = 5

# The read-time log: every turn where the reader had something to say
# is written to region_page_injections — the region, the decision, and the
# PROMPT THAT TRIGGERED IT — and read back on /dev/region-pages.
#
# This exists because the two halves of this feature are not equally visible.
# An injection leaves its block in the prompt journal; a refusal leaves
# nothing, so a floor set too high looks exactly like "nothing was relevant"
# and the feature looks like it is working while delivering nothing. The log
# records injections, nominations that found no page, and near misses
# together, so the three can be counted against each other over real turns.
#
# Turns where nothing came close are NOT recorded. They are almost every
# turn, they carry no signal, and writing them would make the log a
# conversation transcript — which is a different thing, kept elsewhere, under
# rules this table does not want to inherit.
REGION_PAGE_LOG_ENABLED = os.getenv(
    "REGION_PAGE_LOG_ENABLED", "true").lower() == "true"

# Rows kept. A row is a few hundred bytes and only qualifying turns write
# one, so this is months of history at the rate this feature fires. Pruned
# on insert, oldest first.
REGION_PAGE_LOG_KEEP = 500

# Prompt text stored per row. Long enough for a real turn to be recognizable
# and for the probe split to be re-read; short enough that the log is a log.
REGION_PAGE_LOG_PROMPT_CHARS = 2000

# -----------------------------------------------------------------------------
# Memory Walk (Personalized PageRank over the induced memory graph)
# -----------------------------------------------------------------------------
# A multi-hop reranking pass over recall that uses no extracted edges: three
# layers read off columns every memory already has (embedding -> S,
# batch_id -> B, narrative sequence -> Q), mixed by weight and walked from the
# turn's recall results. A memory with low direct similarity to the query but
# tightly bound to two recalled memories, through different routes,
# accumulates mass and surfaces. The walk is a filter over memories that
# exist, never a source of new assertions. See engine/memory_graph.py.
#
# DEFAULT OFF. With this off nothing is built, nothing is logged, and the
# source is not registered. On, the graph is rebuilt at every reflective
# pulse (and on the first turn after a restart), the walk runs on every
# conversation turn, and every turn's outcome is LOGGED — but nothing reaches
# the prompt until MEMORY_WALK_INJECTION_ENABLED is also on. Run log-only
# first: the eligibility share below is meant to be checked against the
# logged mass distributions of your own store, not guessed.
MEMORY_WALK_ENABLED = os.getenv("MEMORY_WALK_ENABLED", "false").lower() == "true"

# Delivery gate, the REGION_PAGE_INJECTION_ENABLED posture. Independent of
# the flag above: the walk can run and log for as long as it takes to judge
# the candidates before any of them is handed to the AI.
MEMORY_WALK_INJECTION_ENABLED = os.getenv(
    "MEMORY_WALK_INJECTION_ENABLED", "false").lower() == "true"

# Layer weights — the walker's die. Pick a road type by weight, then one road
# of that type. Meaning carries the walk; time provides the bridges. Must sum
# to 1. Tune from the attribution log (which layer's candidates get used),
# not by hand.
# Resemblance carries most of the weight because ranking is per moment: a
# seed's whole came-next share lands on two batches and pools, while its
# resemblance share scatters across many neighbours in many batches, so Q
# already punches well above its number once mass is summed per batch.
MEMORY_WALK_LAMBDA_S = 0.7    # resemblance (top-k cosine neighbours)
MEMORY_WALK_LAMBDA_B = 0.2    # same extraction batch
MEMORY_WALK_LAMBDA_Q = 0.1    # adjacent batch in narrative order

# Restart probability. HippoRAG's 0.5 reels the walker back to the seeds
# every other step, which keeps mass one hop out — and one hop out is what
# recall and Scenes already own (the resemblance tail, the rest of the
# seeds' own batches). 0.25 lets mass reach second-order moments — another
# conversation where a similar thing was said, the batch before and after —
# which is the only reach a walk has that nothing else does. The simulator
# on /dev/memory-walk takes this as a per-run knob.
MEMORY_WALK_ALPHA = 0.25
MEMORY_WALK_ITERATIONS = 20

# Where the water is poured. "memories": on the recalled memories, which
# keeps the walk on the turn's own thread. "moments": on every member of
# each recalled memory's batch, split evenly — reaches further, and drags
# the other threads of those evenings along. Simulator toggle; log-only
# default stays on the thread.
MEMORY_WALK_SEED_MODE = os.getenv("MEMORY_WALK_SEED_MODE", "memories")

# The seeds' own batches are the Scene's job (recall found them and
# presents them under their sentence). The walk ranks the OTHER moments.
# Off, it also ranks the seeds' batches (Scene completion), which the
# simulator can show for comparison.
MEMORY_WALK_EXCLUDE_SEED_MOMENTS = True

# Out-degree of the S layer. A guess; check the k-NN degree distribution
# against region sizes — a k that lets the two largest regions dominate rows
# is too high. Row slabs of MEMORY_WALK_BUILD_CHUNK bound the build's
# transient memory (chunk x N floats) instead of the full N x N grid.
MEMORY_WALK_K = 10
MEMORY_WALK_BUILD_CHUNK = 1000

# The unit of output is the MOMENT: a batch the walk reached, presented
# under the narrative sentence extraction already wrote for it, its members
# underneath. Moments logged per turn (top by pooled mass), moments that may
# be injected once a floor exists, members shown per moment (by mass, twins
# collapsed at MEMORY_DEDUP_THRESHOLD), and the cap on dated SINGLES — the
# memories with no batch, which cannot join a moment and ride below them.
MEMORY_WALK_LOG_MOMENTS = 10
MEMORY_WALK_MAX_MOMENTS = 3
MEMORY_WALK_MEMBERS_PER_MOMENT = 3
MEMORY_WALK_LOG_CANDIDATES = 10      # singles logged per turn
MEMORY_WALK_MAX_SINGLES = 2

# Eligibility is a SHARE of the walk, not a raw mass. Raw mass scales with
# how many seeds recall returned, so the same moment scores differently on
# a two-seed turn and a twelve-seed turn; the share of the walk's non-seed
# water does not. One number does two jobs: a moment (or a single) counts
# as REACHED, and is eligible for injection, only if it carries at least
# this share. A trace of water touches nearly every batch at a restart of
# 0.25, so "any mass" counts nothing; 1% is too tight on many-seed turns,
# where the top moments sit right at 1%. 0.5% admits the top two or three
# there and still refuses the case where recall landed on an isolated
# island and everything is a fraction of that. The cap does the counting.
# The raw touched count rides in the log's params for the record. There is
# no separate injection floor.
MEMORY_WALK_MOMENT_MIN_SHARE = 0.005

# Rebuild the graph after every extraction as well as at the pulse. Each
# extraction adds a batch the walk cannot see until the next build; the
# build is sub-second and model-free, and runs on a background thread.
MEMORY_WALK_REBUILD_ON_EXTRACTION = True

# After a failed build, the read path waits this long before trying again,
# so a broken store costs one health event per attempt rather than a second
# and an event on every turn.
MEMORY_WALK_BUILD_RETRY_SECONDS = 600

# Read-time log (walk_injections): one row per turn the walk ran on,
# whatever the outcome — the walk runs every turn, and a refusal must leave
# a trace or a floor set too high is indistinguishable from "nothing nearby".
# Turns on which recall returned nothing are NOT recorded: no seeds, no walk,
# and that is recall's story to tell. Read back on /dev/memory-walk and by
# scripts/walk_log_report.py.
MEMORY_WALK_LOG_ENABLED = os.getenv(
    "MEMORY_WALK_LOG_ENABLED", "true").lower() == "true"
MEMORY_WALK_LOG_KEEP = 2000
MEMORY_WALK_LOG_PROMPT_CHARS = 2000

# -----------------------------------------------------------------------------
# Seam Retrieval (dual-anchor betweenness)
# -----------------------------------------------------------------------------
# explore_between: reads the interstitial region between two cluster centroids
# — memories that relate to both regions without belonging to either. Scored
# by balance, min(sim_A, sim_B), not midpoint proximity. See engine/seam.py.
#
# Pulse-only by design: divergent association belongs to reflection, where a
# wrong connection is cheap to discard — not to direct factual answering.
#
# DEFAULT OFF: nothing seam-facing reaches the AI (no explore_between tool,
# no injected block) until the operator has used the injection simulator on
# /dev/seams to judge block quality against their own store's geometry.
# Flip via env (SEAM_ENABLED=true / SEAM_INJECTION_ENABLED=true) or here;
# both gate at startup registration, so a restart is required.
SEAM_ENABLED = os.getenv("SEAM_ENABLED", "false").lower() == "true"

# Minimum min(sim_A, sim_B) for a memory to count as in the seam. This is
# the tool's replacement for the retrieval relevance floor it deliberately
# reaches around, so it must stay strict — a loose floor converts an insight
# tool into a noise pump. Tune from the logged balance distributions, not
# by relaxing it when seams come back empty (empty is a valid answer).
SEAM_BALANCE_FLOOR = 0.5

# Minimum cosine similarity between the two anchor centroids for the seam
# query to run at all. Near-orthogonal clusters share no seam — the regions
# genuinely don't touch, and the correct output is nothing.
SEAM_INTERCENTROID_GATE = 0.30

# Minimum similarity for snapping an anchor (topic embedding, or a noise/
# unlabeled memory's embedding) to its nearest cluster centroid.
SEAM_ANCHOR_SNAP_FLOOR = 0.35

# Maximum memories returned per seam query.
SEAM_MAX_RESULTS = 5

# Minimum importance for a memory to qualify as seam material. 0.0 = off
# (the default): low-importance connective tissue between two regions tends
# to be good tangential texture, not junk. Raise toward 0.5 only if seams
# start surfacing noise the operator doesn't want.
SEAM_MIN_IMPORTANCE = 0.0

# Pulse-time injection: the AssociativeContextSource reads the conversation's
# position off the warmth cache, runs seams between the top-voted cluster
# pairs, and injects the highest-balance survivors as an <associative_context>
# block (priority 55, below direct semantic recall at 50). Conversation turns
# never receive this block — pulse contexts only.
SEAM_INJECTION_ENABLED = os.getenv("SEAM_INJECTION_ENABLED", "false").lower() == "true"

# Hard cap on injected associative memories. Two is deliberate: the block is
# texture, not a result set, and every extra item is fuel for false coherence.
SEAM_INJECT_MAX_ITEMS = 2

# Cluster pairs interrogated per pulse (from the top 3 voted labels).
SEAM_INJECT_MAX_PAIRS = 2

# Second nominator: recent user turns (and the simulator's prompt) matched
# DIRECTLY against region centroids, so explicitly-named topics can nominate
# regions even when a blended multi-topic sentence keeps their memories out
# of retrieval's top-N. Query votes are unioned with warmth votes; weight
# scales how strongly a named topic competes with lived-context mass (one
# retrieved memory contributes 0.15 warmth, so a 0.4-similarity region match
# at weight 1.0 outvotes ~2 retrieved memories).
SEAM_QUERY_VOTE_WEIGHT = 1.0
SEAM_QUERY_SNAP_FLOOR = 0.25     # min text->centroid similarity to vote
SEAM_QUERY_TOP_REGIONS = 2       # regions nominated per query text
SEAM_QUERY_RECENT_TURNS = 3      # user turns read at pulse time

# Query atomization (nomination path ONLY — retrieval chunking untouched).
# Query texts are split at sentence boundaries instead of character windows:
# topic changes overwhelmingly occur at sentence boundaries in conversational
# register, so sentence atoms stay topically pure where a character window
# straddling a topic change blurs toward the global mean. The full turn also
# votes as a coarse probe (a recall floor for the dominant topic). Both vote
# under the same MAX-merge.
ATOM_MIN_TOKENS = 5              # vote-eligibility floor for sentence atoms
                                 # (chars/4 heuristic; coarse probe exempt —
                                 # a short whole turn still votes)

# Member voting (k-NN classification): an atom is classified by its nearest
# actual memories voting their snapshot labels, not by distance to centroids.
# Dissolves the elongated-region failure — an atom about one END of a
# stretched cluster matches members at that end whose labels are correct,
# regardless of where the centroid sits. Noise/unlabeled hits abstain
# (post-snapshot memories weaken nomination conservatively, by design).
ATOM_KNN_K = 5                   # member-voting neighborhood size
ATOM_KNN_FLOOR = 0.35            # min atom->memory similarity to count a hit
                                 # (starting value; tune from shadow-mode logs
                                 # — NOT unit-aligned with the retrieval floor,
                                 # which applies to a weighted composite score)

# Shadow mode: member voting is computed and logged in the nomination trace
# but NOT acted on — centroid snapping still decides the votes. The decisive
# diagnostic it enables: an atom that snaps to nothing but whose k-NN hits
# carry a CONSISTENT label is a target-side failure (misplaced centroid);
# label-INCOHERENT hits mean a blurred atom no target could fix. Flip to
# False only after the /dev/seams atom table has shown member votes to be
# label-coherent over a real measurement period.
NOMINATION_SHADOW_MODE = True

# -----------------------------------------------------------------------------
# Dual-Track Extraction Settings
# -----------------------------------------------------------------------------
# Both extraction passes run on same trigger (40 unprocessed turns → extract 10).
# Episodic extraction uses topic clustering; factual extraction scans whole batch.
MEMORY_MAX_EPISODIC_PER_EXTRACTION = 6   # Max episodic memories per extraction run
MEMORY_MAX_FACTUAL_PER_EXTRACTION = 8    # Max factual memories per extraction run (facts are granular)

# Output token budget for the unified extraction call (memory/extractor.py).
# Sized for THINKING, not for the memories. The structured payload itself is
# small: 6 episodic + 8 factual + a narrative entry lands around 900 tokens on
# the Sonnet 4.6 tokenizer, ~1.2k on Sonnet 5's (~30% heavier for the same
# text). But adaptive thinking draws from this same budget, so a budget sized
# to the payload alone becomes a truncation risk once thinking is on.
#
# Truncation here is worse than a plain failure. A response cut after the
# ===EPISODIC=== block still satisfies _validate_response_structure (it only
# hard-fails when BOTH section markers are missing), so the batch parses as a
# partial success: facts and the narrative sentence are silently dropped and
# the turns are marked processed and gone. Hence a budget with room to spare
# rather than one sized to the expected output.
MEMORY_EXTRACTION_MAX_TOKENS = 16384

# Extended thinking for the unified extraction call. OFF by default; set to
# true to enable.
#
# Effort is set here rather than inherited from the global default so the
# ingestion path states its own level (effort is only sent alongside a
# thinking block, so ANTHROPIC_THINKING_EFFORT never applies to extraction
# while this is off). "high" always thinks and reasons deeply without the
# open-ended exploration of xhigh/max, which suits a bounded synthesis task
# over ten turns. MEMORY_EXTRACTION_MAX_TOKENS above is already sized for it:
# thinking draws from the same max_tokens as the payload.
MEMORY_EXTRACTION_THINKING_ENABLED = os.getenv(
    "MEMORY_EXTRACTION_THINKING_ENABLED", "false").lower() == "true"
MEMORY_EXTRACTION_THINKING_EFFORT = os.getenv("MEMORY_EXTRACTION_THINKING_EFFORT", "high")

# Topic-Based Extraction Settings (for episodic extraction)
# These control how conversations are clustered into topics before memory creation.
# MEMORY_MIN_TURNS_PER_TOPIC is NOT ENFORCED: it is read into
# MemoryExtractor.__init__ and reported by get_stats(), but never consulted
# when memories are formed. The extraction prompt is what allows single-turn
# topics; the constant documents that intent and is not a dial.
MEMORY_MIN_TURNS_PER_TOPIC = 1  # Allow single-turn topics (importance isn't determined by length)
MEMORY_SKIP_MINOR_TOPICS = True  # Skip topics marked as "minor" significance
MEMORY_LARGE_TOPIC_THRESHOLD = 15  # Topics with more turns may get 2 memories
MEMORY_SMALL_BATCH_THRESHOLD = 10  # Below this turn count, preserve all topics (don't skip minor)

# Importance floor for memory storage
# Memories rated below this threshold are not stored (filters trivial content)
# Scale: 0.0-1.0 (normalized from 1-10 LLM rating, e.g., 3/10 = 0.3)
# - 0.1-0.2: Trivial or forgettable (LLM instructed to skip these)
# - 0.3-0.4: Minor but notable details
# - 0.5-0.7: Useful information, moderate preferences
# - 0.8-1.0: Major decisions, significant events
MEMORY_IMPORTANCE_FLOOR = 0.3  # Don't store memories below this (rating < 3/10)

# Retrieval scoring: meaning earns the place, importance and freshness scale it.
#
#   score = cosine * (1 + MEMORY_IMPORTANCE_BOOST * importance
#                       + MEMORY_FRESHNESS_BOOST * freshness)
#
# Importance and freshness MULTIPLY semantic similarity; they never add to it.
# A memory unrelated to the query therefore scores near zero however new or
# important it is, and the relevance floor means the same thing for every
# memory. Among memories that ARE about the query, the newer and the more
# important one ranks higher: recency is the stronger signal for truth, since
# corrections and updates are newer than what they supersede.
#
# Why not a weighted sum (for example 0.60 semantic + 0.15 importance + 0.25
# freshness): importance and freshness do not depend on the query, so added
# in they are a head start granted on every query. Under those weights a
# two-day-old memory rated 0.8 scores 0.35, the relevance floor itself,
# before meaning counts, and conversational prompts seldom match stored
# memories closely enough for the semantic term to outweigh that. Recall
# then goes mostly to whatever is recent. Recent context has other carriers
# (the conversation window, the narrative buffer, active thoughts); this
# path's job is relevance.
#
# The freshness boost matches the freshness-to-similarity ratio explore mode
# uses (0.15 / 0.50). Session-scoped recency is the Warmth Cache, below.
MEMORY_IMPORTANCE_BOOST = 0.25  # +25% for importance 1.0
MEMORY_FRESHNESS_BOOST = 0.30   # +30% for a memory said today, decaying by half-life

# Ceiling on the total multiplier a memory's cosine can receive: importance
# and freshness (at most 1.55 together) and then warmth (up to 1.40). Without
# it the two stack to 2.17 and a fresh, warm memory clears the 0.35 floor at
# 0.16 cosine. At 1.70 an older warm thread keeps its full warmth lift
# (1.15 * 1.40 = 1.61) and nothing clears the floor below 0.21 cosine.
MEMORY_BOOST_CAP = 1.70

# -----------------------------------------------------------------------------
# Memory Warmth Cache System
# -----------------------------------------------------------------------------
# The Warmth Cache provides session-scoped memory boosting for conversational
# continuity. It tracks two types of "warmth":
#
# 1. Retrieval Warmth: Memories that were retrieved and injected in recent turns
#    - Ensures recently discussed topics stay accessible even if next query
#      doesn't directly reference them
#    - Example: Discussed "the film's awards", user asks "who directed it?"
#      The award memory stays warm even though "directed" doesn't match "awards"
#
# 2. Topic Warmth: Memories semantically related to retrieved memories
#    - Pre-warms associated memories for predictive loading
#    - Uses same-session clustering + embedding similarity
#    - Example: Retrieve "won 11 awards" → pre-warm "directed by ..."
#
# Both decay each turn, creating a natural conversational memory window.
#
# Warmth is applied MULTIPLICATIVELY: adjusted = base * (1 + warmth).
# This ensures low-relevance warm memories cannot outrank high-relevance cold ones.
# A warmth of 0.25 gives a 25% boost proportional to base relevance score.
# The result is capped at cosine * MEMORY_BOOST_CAP (see above).
WARMTH_RETRIEVAL_INITIAL = 0.15     # Boost for directly retrieved memories
WARMTH_RETRIEVAL_DECAY = 0.6        # Per-turn decay multiplier (4-turn lifespan)
WARMTH_TOPIC_INITIAL = 0.10         # Boost for associated memories
WARMTH_TOPIC_DECAY = 0.5            # Per-turn decay multiplier (3-turn lifespan)
WARMTH_CAP = 0.40                   # Maximum combined warmth factor (40% max boost)
WARMTH_TOPIC_SIMILARITY_THRESHOLD = 0.5   # Min similarity for topic association
WARMTH_TOPIC_MAX_EXPANSION = 20     # Cap on topic-warm memories per turn

# Over-fetch multiplier for warmth-based re-ranking
# We fetch more candidates than needed, apply warmth, re-rank, then take top N
MEMORY_OVERFETCH_MULTIPLIER = 2.4

# -----------------------------------------------------------------------------
# Query-Side Chunking Settings
# -----------------------------------------------------------------------------
# Long user inputs produce unfocused embeddings (centroid blur). To keep each
# retrieval vector semantically tight, inputs above a token threshold are split
# into overlapping chunks by token count — the same principle that makes corpus-
# side chunking work in RAG, applied to the query.
#
# Each chunk gets its own retrieval pass with the standard per-query budget.
# Results are merged by memory ID (keeping the max score), deduplicated, and
# ranked through the standard warmth pipeline. The final cap grows sublinearly:
# base budget (5+5) + EXTRA_BUDGET per additional chunk, so multi-topic inputs
# get broader coverage without linearly inflating prompt size.
#
# Token counts are estimated via character heuristic (chars / 4).
# The embedding sweet spot is roughly 30-150 tokens; 90 keeps each vector
# focused with enough context for strong semantic signal.
#
# Chunks overlap by 25% on each boundary so concepts that straddle a split
# appear fully in at least one chunk. Stride = chunk_size - overlap.
MEMORY_CHUNK_TOKEN_SIZE = 90          # Target tokens per chunk (char heuristic: * 4 = ~360 chars)
MEMORY_CHUNK_MIN_THRESHOLD = 90       # Below this token count, skip chunking entirely
MEMORY_CHUNK_OVERLAP_RATIO = 0.25     # Fraction of chunk size to overlap at each boundary
MEMORY_CHUNK_EXTRA_BUDGET = 3         # Extra memories (across both categories) per additional chunk

# =============================================================================
# DECAY CATEGORY CONFIGURATION
# =============================================================================
# Memories are assigned a decay_category that controls how quickly they fade
# from relevance. This affects the freshness score used in memory retrieval.
#
# NO memory is exempt from decay. Even high-importance facts and preferences
# decay over time — semantic similarity and importance scoring at retrieval
# time are sufficient to surface old-but-relevant memories without needing
# to artificially pin freshness to 1.0.
#
# Categories:
#   - permanent: Slow decay. For high-importance facts and lasting preferences.
#                Still decays, just on a much longer timescale (90-day half-life).
#   - standard:  Normal decay rate. For events, discussions, and insights
#                that stay relevant for weeks.
#   - ephemeral: Fast decay. For time-bound observations, current mood,
#                temporary circumstances that lose relevance quickly.
#
# The half-life is the number of days until a memory's freshness score drops
# to 50% of its original value. After 2 half-lives it's at 25%, etc.
#
# Decay category is inferred from memory_type and importance at extraction
# time - no additional LLM call required.
#
# FUTURE: Consider retrieval-based freshness reset — memories that keep getting
# accessed could have their effective age reduced, allowing the system to
# organically preserve memories that prove their worth through actual use
# rather than relying on birth-time classification alone.
DECAY_HALF_LIFE_PERMANENT = 90.0  # 90 days - slow decay for high-importance memories
DECAY_HALF_LIFE_STANDARD = 14.0   # 14 days - normal memories
DECAY_HALF_LIFE_EPHEMERAL = 7.0   # 7 days - fast-fading observations

# =============================================================================
# TEMPORAL BEARINGS
# =============================================================================
# The anchor calendar, rendered as offsets from now ("4 days since the trip
# ended", "11 days until the dentist appointment"). The AI's prompt carries a
# LABEL for now — day, date, clock time — but a label is not a position;
# people locate themselves relationally. This block supplies the relations.
#
# Personal anchors live in calendar_anchors and are curated by hand or by the AI
# via manage_anchors. General anchors (holidays, seasons) are computed, never
# stored, and admitted only near now.
#
# The block ships on the live message, never the cached prefix: every line is
# relative to now, so every line changes as now moves.
TEMPORAL_BEARINGS_ENABLED = os.getenv("TEMPORAL_BEARINGS_ENABLED", "true").lower() == "true"
# Bearings review (agency/bearings_briefing.py): on the action pulse, list the
# personal anchors whose nearest boundary is at least this many days past, so
# settled events get retired instead of riding every prompt forever. Anchors
# have no expiry of their own; this is the push that replaces remembering.
BEARINGS_REVIEW_SETTLED_DAYS = int(os.getenv("BEARINGS_REVIEW_SETTLED_DAYS", "30"))

# =============================================================================
# SYSTEM PULSE CONFIGURATION
# =============================================================================
# Pulses fire on a wall-clock SCHEDULE (see agency/pulse_schedule/), not on
# idle-interval countdowns. The default rhythm is seeded into the
# pulse_schedule table on first boot (action 10:00 & 14:00, reflective 03:00,
# all daily) and tuned from there by the AI via the manage_pulse_schedule tool.
SYSTEM_PULSE_ENABLED = os.getenv("SYSTEM_PULSE_ENABLED", "true").lower() == "true"

# Timezone the schedule is interpreted in. DST-aware (so "10:00" stays 10:00
# across DST), and anchored in config rather than the host OS so the schedule
# means the same thing on the VPS and in ephemeral containers. Use an IANA
# name like "Europe/Berlin" (which follows DST), not a fixed-offset
# abbreviation like "CET".
PULSE_SCHEDULE_TIMEZONE = os.getenv("PULSE_SCHEDULE_TIMEZONE", "UTC")

# How often the scheduler thread wakes to check for due pulses/reminders.
PULSE_SCHEDULER_CHECK_INTERVAL = float(os.getenv("PULSE_SCHEDULER_CHECK_INTERVAL", "15"))

# Reminders auto-complete when their pulse finishes cleanly; one that stays
# TRIGGERED this long means the run failed, and the scheduler re-fires it.
REMINDER_RETRY_GRACE_SECONDS = float(os.getenv("REMINDER_RETRY_GRACE_SECONDS", "900"))

# A pulse firing more than this many seconds after its scheduled minute is
# treated as a catch-up (after downtime) rather than an on-time fire, and gets
# the "time away" note. Also the slack that keeps a normal fire from being
# mislabeled when the tick lands a few seconds late.
PULSE_CATCHUP_GRACE_SECONDS = float(os.getenv("PULSE_CATCHUP_GRACE_SECONDS", "120"))

# =============================================================================
# MEMORY METACOGNITION CONFIGURATION
# =============================================================================
# Metacognition gives the AI structural self-awareness about its memory store.
# Three components: MemoryObserver (signal detection), BridgeManager (bridge
# memory lifecycle), and Memory Self-Model (ambient awareness every turn).
# Runs during reflective pulse only.
METACOGNITION_ENABLED = os.getenv("METACOGNITION_ENABLED", "true").lower() == "true"
BRIDGE_EFFECTIVENESS_WINDOW_DAYS = int(os.getenv("BRIDGE_EFFECTIVENESS_WINDOW_DAYS", "14"))
BRIDGE_SELF_SUSTAINING_ACCESS_COUNT = int(os.getenv("BRIDGE_SELF_SUSTAINING_ACCESS_COUNT", "3"))
BRIDGE_MAX_ATTEMPTS = int(os.getenv("BRIDGE_MAX_ATTEMPTS", "3"))
OBSERVER_ROLLING_WINDOW = int(os.getenv("OBSERVER_ROLLING_WINDOW", "20"))
SELF_MODEL_MAX_TOKENS = 250  # Hard cap on self-model size (approximate token count)

# =============================================================================
# CURIOSITY ENGINE CONFIGURATION
# =============================================================================
# The curiosity engine gives the AI topics to explore during conversation.
# It identifies both dormant topics from memory AND fresh discoveries,
# using weighted random selection for natural variety.
CURIOSITY_ENABLED = os.getenv("CURIOSITY_ENABLED", "true").lower() == "true"

# Dormant revival settings - resurface old forgotten topics
CURIOSITY_DORMANT_DAYS = 7            # Topic "dormant" after 7 days without access
CURIOSITY_DORMANT_MIN_AGE_DAYS = 2    # Minimum age for never-accessed memories to be dormant
CURIOSITY_MIN_IMPORTANCE = 0.4        # Minimum memory importance for dormant

# Fresh discovery settings - explore new interesting information
CURIOSITY_FRESH_HOURS = 48            # Memories within 48h are "fresh"
CURIOSITY_FRESH_MIN_IMPORTANCE = 0.5  # Include MEDIUM importance (0.55) memories

# Interaction tracking - ensure topics are actually explored
CURIOSITY_MIN_INTERACTIONS = 2        # Minimum exchanges before "explored" is valid

# Cooldown periods (hours) - scaled based on exploration depth
CURIOSITY_COOLDOWN_EXPLORED_MIN = 4   # Shallow exploration minimum
CURIOSITY_COOLDOWN_EXPLORED_MAX = 48  # Deep exploration maximum
CURIOSITY_COOLDOWN_PER_INTERACTION = 8  # Hours added per interaction
CURIOSITY_COOLDOWN_DEFERRED = 2       # "not now" - brief cooldown
CURIOSITY_COOLDOWN_DECLINED = 72      # User rejected - 3 days

# Selection weights - influence probability of topic selection
CURIOSITY_WEIGHT_DORMANCY = 1.5       # Weight multiplier for dormant topics
CURIOSITY_WEIGHT_FRESHNESS = 1.8      # Weight multiplier for fresh discoveries
CURIOSITY_WEIGHT_IMPORTANCE = 2.0     # Weight multiplier for memory importance

# Isolation source - alternates with the analyzer to pull candidates from
# HDBSCAN noise points (memories with no cluster neighbors). Counter-balances
# dense bulk-ingested content (e.g. novels) that would otherwise dominate the
# importance/dormancy signal. Depends on the cluster cache being populated by
# the reflection pipeline; when cold, the engine falls back to analyzer-only.
CURIOSITY_ISOLATION_ENABLED = os.getenv("CURIOSITY_ISOLATION_ENABLED", "true").lower() == "true"
CURIOSITY_ISOLATION_MIN_IMPORTANCE = 0.5
CURIOSITY_ISOLATION_WEIGHT_DISTANCE = 2.0     # Weight multiplier for cosine distance to nearest cluster
CURIOSITY_ISOLATION_WEIGHT_IMPORTANCE = 1.5   # Weight multiplier for noise-point importance

# External feed - dice-roll source of standing outside-world interests.
# Rolled BEFORE the analyzer/isolation alternation; on a hit, curiosity picks
# from the list below instead of mining memory (a miss leaves the alternation
# untouched). Only topic *selection* happens here — the actual "pull something
# interesting" happens at pulse time via the AI's normal tools (web search).
# The list ships empty: add the standing interests you want explored, each a
# dict with "topic" (what to look for), "context" (why it matters, shown to
# the AI) and "weight" (bias in the weighted-random pick). With an empty list
# the external roll is skipped.
CURIOSITY_EXTERNAL_ENABLED = os.getenv("CURIOSITY_EXTERNAL_ENABLED", "true").lower() == "true"
CURIOSITY_EXTERNAL_CHANCE = 0.2  # Probability the dice roll lands on "external"
CURIOSITY_EXTERNAL_INTERESTS = []

# =============================================================================
# GROWTH THREADS CONFIGURATION
# =============================================================================
# Growth threads are long-term developmental aspirations that sit between
# active thoughts and memories. They track patterns the AI wants to integrate
# over weeks or months, evolving through stages: seed → growing → integrating.
GROWTH_THREADS_ENABLED = os.getenv("GROWTH_THREADS_ENABLED", "true").lower() == "true"

# The active-thread cap (seed + growing + integrating) is MAX_ACTIVE_THREADS
# in agency/growth_threads/manager.py.

# Prompt priority: after active thoughts (18), before intentions (22)
GROWTH_THREADS_PRIORITY = 20

# =============================================================================
# NARRATIVE BUFFER CONFIGURATION
# =============================================================================
# The narrative buffer is a rolling window of recent conversation arcs.
# Each time the integration pipeline processes a batch of ~10 turns, it
# produces one to three sentences describing the narrative arc of that
# stretch. Six entries are kept in a FIFO buffer, giving ~60 turns of
# ambient context about "what's been going on" — the layer between the
# live conversation window and long-term atomic memories.
NARRATIVE_BUFFER_ENABLED = os.getenv("NARRATIVE_BUFFER_ENABLED", "true").lower() == "true"

# Number of narrative entries (1-3 sentences each) to keep in the rolling buffer.
NARRATIVE_BUFFER_SIZE = 6

# Prompt priority: after core memory (10), before active thoughts (18).
# This is ambient context about recent experience — "what's been happening."
NARRATIVE_BUFFER_PRIORITY = 16

# =============================================================================
# THOUGHT BUFFER CONFIGURATION
# =============================================================================
# Negative provenance: where the AI has already looked and not found it. The
# narrative buffer tells the story of a stretch; this tells the actions
# underneath it that left no other trace — the empty lookups, the message
# considered and not sent.
THOUGHT_BUFFER_ENABLED = os.getenv("THOUGHT_BUFFER_ENABLED", "true").lower() == "true"

# Window in days, not a count. At day granularity a count maps to nothing else
# in the system; a day span maps to the frame core/bearings.py already computes
# in. Three rather than two so it bridges a weekend.
THOUGHT_BUFFER_WINDOW_DAYS = 3

# Render-side cap on entries shown: the most recent N inside the window. On
# a busy instance the day window alone does not bound the block's length.
# None = unlimited.
THOUGHT_BUFFER_MAX_ENTRIES = 10

# Chat sets qualify for the end-of-set nudge past this many passes. Pulses
# always qualify regardless of pass count: an action pulse that considers
# sending something and declines may run two passes and produce no output at
# all, and that set is exactly the one whose work vanishes completely.
THOUGHT_BUFFER_MIN_PASSES = 3

# Prompt priority: live_message placement, after self_correction (87). Per-turn
# volatile, so it must stay out of the cached system prefix.
THOUGHT_BUFFER_PRIORITY = 88

# =============================================================================
# NARRATIVE TIMELINE CONFIGURATION
# =============================================================================
# The narrative timeline is a persistent, searchable archive of conversation
# arc summaries. Each batch summary from the extraction pipeline is stored
# with a vector embedding and a monotonic sequence number, enabling both
# semantic search and chronological timeline traversal.
#
# Unlike the rolling buffer (which is a FIFO window for ambient context),
# the timeline retains every summary permanently and supports search/explore
# tools for episodic recall — "remember that time we..."
NARRATIVE_TIMELINE_ENABLED = os.getenv("NARRATIVE_TIMELINE_ENABLED", "true").lower() == "true"

# How many entries to walk in each direction when building an episode window.
# A search match returns the central entry ± this many neighbors.
NARRATIVE_SEARCH_WINDOW = 6

# Maximum number of candidate windows returned per search.
NARRATIVE_SEARCH_CANDIDATES = 5

# Minimum weighted window score to include in results.
NARRATIVE_SEARCH_MIN_SCORE = 0.25

# Window scoring weights: linear decay from center.
# Center entry gets weight 1.0; each step outward reduces by this amount.
# With window=6 and decay_step=0.15: weights are 1.0, 0.85, 0.70, 0.55, 0.40, 0.25, 0.10
NARRATIVE_WINDOW_DECAY_STEP = 0.15

# =============================================================================
# DOCUMENT PROVENANCE CONFIGURATION
# =============================================================================
# Phase 0 recorder (docs/reference/DOCUMENT_PROVENANCE.md): every file-
# sandbox operation records a touch, and the memory extractor stamps its
# batch_id onto pending touches — so files share provenance with the
# memories and narrative entry of the episode that produced them. Metadata
# only; file content never enters the database (Rules 1 and 2, see
# memory/document_registry.py). The later phases (scene join lines, the
# quarantined search index, narrative mention) have their own knobs below.
DOC_PROVENANCE_ENABLED = os.getenv("DOC_PROVENANCE_ENABLED", "true").lower() == "true"

# Phase 1 — retrieval-time joining. Scenes and narrative windows list the
# files their episodes touched, as metadata pointers (path/title/kind);
# read_file is the depth affordance. The touch log is complete; the prompt
# line is curated.
DOC_SCENE_JOIN_ENABLED = os.getenv("DOC_SCENE_JOIN_ENABLED", "true").lower() == "true"

# Cap on file lines per scene block / narrative window. Overflow is shown
# as an explicit "(+N more...)" line, never silently truncated.
DOC_SCENE_JOIN_MAX_FILES = int(os.getenv("DOC_SCENE_JOIN_MAX_FILES", "3"))

# The file footnote: a solo retrieved memory whose episode *produced* a
# file (mutations only, never reads) gets one compact pointer line. Touches
# never vote on scene formation — this is presentation, not evidence.
DOC_FILE_FOOTNOTE_ENABLED = os.getenv("DOC_FILE_FOOTNOTE_ENABLED", "true").lower() == "true"

# Phase 2 — the quarantined document index and the search_files tool.
# Gists (one line of the author's own leading content, never an LLM
# distillation) are embedded so files are findable by meaning across the
# folder taxonomy — the library query ("everything about X") that folder
# structure cannot answer at any naming discipline. Quarantine is absolute:
# these vectors are read by exactly one code path (the search_files tool)
# and never feed retrieval, scene clustering, associative context, or any
# ambient block. Disabling this kills the index and the tool together.
DOC_INDEX_ENABLED = os.getenv("DOC_INDEX_ENABLED", "true").lower() == "true"

# Maximum results per search_files call.
DOC_SEARCH_MAX_RESULTS = int(os.getenv("DOC_SEARCH_MAX_RESULTS", "8"))

# Minimum cosine similarity for a file to appear in search_files results.
DOC_SEARCH_MIN_SCORE = float(os.getenv("DOC_SEARCH_MIN_SCORE", "0.25"))

# Phase 4 — narrative mention. The extraction prompt is told which files
# were touched during the batch's turns, so the narrative sentence can name
# them ("...and wrote the findings to research/gap-audit.md"). Paths enter
# the ambient buffer through the one pipeline allowed to write there —
# extraction is the front door, not a side channel. The list is available
# context, not an instruction: the extractor may decline to mention files
# that aren't part of the stretch's story.
DOC_NARRATIVE_MENTION_ENABLED = os.getenv("DOC_NARRATIVE_MENTION_ENABLED", "true").lower() == "true"

# =============================================================================
# PROJECTS CONFIGURATION
# =============================================================================
# Projects are structured multi-step plans with progress tracking.
# The AI can create, update, and track projects with ordered actions.
# Concurrent active projects are supported; they surface in the prompt only
# via (project: Name) tags on active thoughts, so raising this does not bloat
# the standing prompt.
PROJECTS_ENABLED = os.getenv("PROJECTS_ENABLED", "true").lower() == "true"

# Maximum number of active (non-paused/completed/abandoned) projects at once.
# TODO: this ceiling will eventually need a cleanup pass — once stale/forgotten
# active projects start accumulating, add a sweeper that auto-pauses or
# abandons projects with no recent action/thought activity.
PROJECTS_MAX_ACTIVE = 25

# =============================================================================
# WEB UI CONFIGURATION
# =============================================================================
# FastAPI + WebSocket server for the browser interface.
# WEB_HOST is the address the server listens on. The default, 127.0.0.1, is
# reachable from this computer only: right for a home install, and right
# behind nginx on a server. Set 0.0.0.0 to accept connections from other
# devices on the network, and only once an account has a password.
WEB_HOST = os.getenv("WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
WEB_AUTH_PASSWORD = os.getenv("WEB_AUTH_PASSWORD", "")

# On connect (fresh login or page reload) the server replays the tail of the
# stored conversation so the browser transcript isn't blank. Counted in
# exchanges (a user message + the AI's reply); the server fetches roughly
# double this many rows to cover both sides. Set to 0 to disable replay.
WEB_HISTORY_REPLAY_EXCHANGES = int(os.getenv("WEB_HISTORY_REPLAY_EXCHANGES", "5"))

# =============================================================================
# VOICE PIPELINE CONFIGURATION (Gemini STT/TTS)
# =============================================================================
# Gemini owns ears and mouth; Claude stays the brain. GEMINI_API_KEY is
# defined in the LLM section above and is shared with the voice pipeline.
#
# Model IDs drift — verify with scripts/check_gemini_voice.py after changing.
GEMINI_STT_MODEL = os.getenv("GEMINI_STT_MODEL", "gemini-3.5-flash")
GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-3.1-flash-tts-preview")
GEMINI_TTS_VOICE = os.getenv("GEMINI_TTS_VOICE", "Puck")

VOICE_STT_PROVIDER = os.getenv("VOICE_STT_PROVIDER", "gemini")
VOICE_TTS_PROVIDER = os.getenv("VOICE_TTS_PROVIDER", "gemini")

# Raw-PCM audio formats
VOICE_STT_SAMPLE_RATE = 16000   # Assumed rate for raw-PCM uploads (browser containers carry their own)
VOICE_TTS_SAMPLE_RATE = 24000   # Gemini TTS PCM output (24kHz 16-bit mono)
VOICE_SAMPLE_WIDTH = 2          # 16-bit samples

# Device auth tokens for /voice/*, for clients with no web session. Format:
# label1:token1,label2:token2 (generate with scripts/generate_voice_token.py).
# Empty = no token is accepted and voice needs a logged-in web session, which
# is the normal setup.
VOICE_API_TOKENS = os.getenv("VOICE_API_TOKENS", "")

# Cap on characters actually synthesized to speech ON THE BATCH PATH
# (/voice/talk). Longer replies are cut at a sentence boundary for AUDIO
# ONLY — the full text still reaches the chat transcript. 750 chars ≈ 50s of
# spoken audio ≈ 25-30s of TTS synthesis; an unbounded reply can outlast the
# 60s nginx proxy window and return a 504. 0 disables.
# The streaming path (/voice/talk/stream) needs no cap: playback starts
# after about a second regardless of length.
VOICE_TTS_MAX_CHARS = int(os.getenv("VOICE_TTS_MAX_CHARS", "750"))

# Per-reply audio button: GET /voice/replay/{id}
# synthesizes any assistant reply on demand and holds the PCM in a small
# in-memory cache so replays are instant; the voice routes tee the audio
# they just spoke into the same cache. The TTL defaults to 15 minutes; the
# byte cap LRU-evicts (a capped reply is ~2.4 MB, so 48 MB ≈ 20 replies).
VOICE_REPLAY_ENABLED = os.getenv("VOICE_REPLAY_ENABLED", "true").lower() == "true"
VOICE_REPLAY_TTL_SECONDS = int(os.getenv("VOICE_REPLAY_TTL_SECONDS", "900"))
VOICE_REPLAY_CACHE_MAX_BYTES = int(
    os.getenv("VOICE_REPLAY_CACHE_MAX_BYTES", str(48 * 1024 * 1024)))

# Streaming voice: text-chunk sizing for the streamed-TTS relay. Chunk size
# is a prosody dial, not a latency one — time-to-first-audio is flat across
# text lengths. First chunk is always the first sentence (fastest first
# word); later chunks accumulate to ~TARGET chars ending on a sentence
# boundary. MAX is the run-on backstop: a buffer with no sentence end gets
# hard-cut there.
VOICE_STREAM_CHUNK_TARGET = int(os.getenv("VOICE_STREAM_CHUNK_TARGET", "300"))
VOICE_STREAM_CHUNK_MAX = int(os.getenv("VOICE_STREAM_CHUNK_MAX", "1200"))

# =============================================================================
# LIVE VOICE (Gemini Live API session)
# =============================================================================
# One persistent bidirectional session per phone carrying the assembled
# prompt as its system instruction. The provider is the CPU; the prompt is
# the identity. Verify a model ID with scripts/check_gemini_live.py: the
# default is a Live model, while gemini-3.8-flash is not one on either API
# surface.
VOICE_LIVE_ENABLED = os.getenv("VOICE_LIVE_ENABLED", "false").lower() == "true"
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview")
GEMINI_LIVE_VOICE = os.getenv("GEMINI_LIVE_VOICE", GEMINI_TTS_VOICE)
# API surface for the Live client ("" = SDK default). The default surface
# rejects `proactivity`; "v1alpha" accepts it. Features a surface rejects
# are dropped at connect and logged
# (voice/live/settings.py:drop_rejected_field).
GEMINI_LIVE_API_VERSION = os.getenv("GEMINI_LIVE_API_VERSION", "v1alpha")
# Thinking level for the live model ("" = leave the model's default). A
# spoken reply cannot wait on deep reasoning; depth lives in the pulses.
VOICE_LIVE_THINKING_LEVEL = os.getenv("VOICE_LIVE_THINKING_LEVEL", "")
# Server-side voice activity detection. Sensitivities are HIGH/LOW; the two
# durations are milliseconds. Larger SILENCE_MS tolerates longer pauses
# mid-sentence at the cost of reply latency.
VOICE_LIVE_VAD_START = os.getenv("VOICE_LIVE_VAD_START", "HIGH")
VOICE_LIVE_VAD_END = os.getenv("VOICE_LIVE_VAD_END", "HIGH")
VOICE_LIVE_PREFIX_MS = int(os.getenv("VOICE_LIVE_PREFIX_MS", "200"))
VOICE_LIVE_SILENCE_MS = int(os.getenv("VOICE_LIVE_SILENCE_MS", "800"))
# Let the model stay silent when the speech was not addressed to it, and
# adapt to the speaker's tone. Both are model-dependent: on
# gemini-3.1-flash-live-preview proactive audio is accepted on v1alpha and
# affective dialog is rejected on both surfaces ("invalid argument"). Both
# default off: on a phone picked up to talk to the AI, every utterance is
# for it, and a guaranteed answer beats the ability to ignore side chatter.
VOICE_LIVE_PROACTIVE = os.getenv("VOICE_LIVE_PROACTIVE", "false").lower() == "true"
# Google Search grounding alongside the function tools, as the text path
# attaches it for Gemini (scripts/check_gemini_live.py --with-search
# exercises it). The daily search budget is not enforced on the live path.
VOICE_LIVE_NATIVE_SEARCH = os.getenv("VOICE_LIVE_NATIVE_SEARCH", "true").lower() == "true"
VOICE_LIVE_AFFECTIVE = os.getenv("VOICE_LIVE_AFFECTIVE", "false").lower() == "true"
# Context window compression keeps a session open indefinitely: when the
# context passes TRIGGER tokens the server slides it down to TARGET.
VOICE_LIVE_COMPRESS_TRIGGER_TOKENS = int(os.getenv("VOICE_LIVE_COMPRESS_TRIGGER_TOKENS", "100000"))
VOICE_LIVE_COMPRESS_TARGET_TOKENS = int(os.getenv("VOICE_LIVE_COMPRESS_TARGET_TOKENS", "50000"))
# Lifecycle: close a session with no speech either way for this long
# (the phone keeps streaming silence to the server meanwhile, which the
# provider bills as audio input — the cost of a long idle window);
# reconnect this many seconds before a GoAway deadline; cap reconnects.
VOICE_LIVE_IDLE_SECONDS = int(os.getenv("VOICE_LIVE_IDLE_SECONDS", "900"))
VOICE_LIVE_GOAWAY_MARGIN_SECONDS = int(os.getenv("VOICE_LIVE_GOAWAY_MARGIN_SECONDS", "5"))
VOICE_LIVE_MAX_RECONNECTS = int(os.getenv("VOICE_LIVE_MAX_RECONNECTS", "5"))

# User settings file for voice preferences
USER_SETTINGS_PATH = DATA_DIR / "user_settings.json"

# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_TO_FILE = True
LOG_TO_CONSOLE = True

# =============================================================================
# HEALTH LEDGER CONFIGURATION
# =============================================================================
# Rotating JSONL error log for AI-accessible health monitoring.
# The AI reads this via the health_check tool for infrastructure awareness.
# Errors are also emitted to stderr for journalctl visibility.
HEALTH_LEDGER_PATH = LOGS_DIR / "health_ledger.jsonl"
HEALTH_LEDGER_MAX_LINES = int(os.getenv("HEALTH_LEDGER_MAX_LINES", "400"))

# Content quarantine: full payloads for content-filter (400) incidents, kept
# for human review. A paired health event makes each incident visible to the
# health_check tool (and therefore to reflective pulses).
CONTENT_QUARANTINE_PATH = LOGS_DIR / "content_quarantine.jsonl"
CONTENT_QUARANTINE_MAX_LINES = int(os.getenv("CONTENT_QUARANTINE_MAX_LINES", "200"))

# Tool-selection telemetry: records which tool the model selects in which
# processing context.
TOOL_TELEMETRY_PATH = LOGS_DIR / "tool_selection.jsonl"
TOOL_TELEMETRY_MAX_LINES = int(os.getenv("TOOL_TELEMETRY_MAX_LINES", "10000"))

# Native tool search: serve a lean resident core per context plus a tool-search
# tool, with all other tools deferred (loaded on demand). Set to "false" to
# instantly revert to the full resident tool set in every context. Reflection
# is unaffected either way.
TOOL_SEARCH_ENABLED = os.getenv("TOOL_SEARCH_ENABLED", "true").lower() == "true"

# Tool display cards: opt-in presenters turn selected tool results into small
# typed payloads rendered as inline cards in the web chat (see
# agency/tools/presentation.py). Set to "false" to kill the whole layer — no
# tool_display messages are sent and the web chat shows no cards.
TOOL_DISPLAY_ENABLED = os.getenv("TOOL_DISPLAY_ENABLED", "true").lower() == "true"

# Per-view kill switch: comma-separated view names that must not display —
# hidden views are never emitted live and are filtered out of history replay.
# Defaults to hiding memory_results: a card broadcasts raw retrieval to the
# whole room, but for memories the AI's own prose is the privacy filter — it
# reads the retrieval and decides what's appropriate to repeat. A card would
# bypass that editorial layer and surface memory content (including
# reflections about specific people) picked by embedding similarity alone.
# No built-in presenter emits memory_results (search_memories emits a
# search_receipt: query + count, no contents); the default entry keeps the
# view suppressed if one is ever added.
TOOL_DISPLAY_HIDDEN_VIEWS = frozenset(
    v.strip() for v in
    os.getenv("TOOL_DISPLAY_HIDDEN_VIEWS", "memory_results").split(",")
    if v.strip()
)

# The Shelf: the canvas pane's second tab, listing the standing inventory
# (projects, reading sessions, watches) read straight from SQLite with no
# model in the loop (agency/shelf.py). Who sees it:
#   "admin" — the web admin only (default). The shelf is a raw read of
#             the AI's own tables, the same class of surface as the
#             admin-only paths; everyone else gets no shelf_state and no
#             Shelf tab.
#   "all"   — every connected user.
SHELF_VISIBILITY = os.getenv("SHELF_VISIBILITY", "admin").strip().lower()

# Days without activity before a shelf card renders in its stale styling.
# A visual nudge only: nothing is hidden or expired by it.
SHELF_STALE_DAYS = int(os.getenv("SHELF_STALE_DAYS", "14"))

# The Desk: the canvas pane's third tab, the human's own work in hand
# (agency/desk.py, docs/guides/DESK_USER_GUIDE.md). Admin only; there is no
# visibility switch. Threads with no activity for this many days render
# stale, same nudge-only rule as the Shelf (defaults to SHELF_STALE_DAYS).
DESK_STALE_DAYS = int(os.getenv("DESK_STALE_DAYS", str(SHELF_STALE_DAYS)))

# Finished work folds off a card's rail under "N done": a merged or closed
# pull request at once, a session once it has gone this many days without
# reporting. A fold, not a delete; the chips are one click away.
DESK_DONE_AFTER_DAYS = int(os.getenv("DESK_DONE_AFTER_DAYS", "2"))

# Longest scrap the tray accepts, in characters. A scrap is a detail, not a
# document; present_document's 200k cap is the wrong scale here.
DESK_SCRAP_MAX_CHARS = int(os.getenv("DESK_SCRAP_MAX_CHARS", "20000"))

# Longest state/next line and thread name. One line, not a paragraph.
DESK_LINE_MAX_CHARS = int(os.getenv("DESK_LINE_MAX_CHARS", "280"))

# The clerk. DESK_ENABLED gates the manage_desk tool and the tray briefing;
# the tab itself stays. DESK_OWNER is whose desk the AI reads and files —
# the web admin's, which is the only desk.
DESK_ENABLED = os.getenv("DESK_ENABLED", "true").strip().lower() in ("1", "true", "yes")
DESK_OWNER = os.getenv("DESK_OWNER", "").strip().lower() or ADMIN_USERNAME

# A scrap younger than this is left out of the action-pulse briefing, so the
# clerk never files something the human is still pasting around.
DESK_TRAY_GRACE_MINUTES = int(os.getenv("DESK_TRAY_GRACE_MINUTES", "10"))

# Bounds on what one briefing carries: at most this many scraps, each cut
# to this many characters. The rest wait for the next pulse or the tool.
DESK_BRIEFING_MAX_SCRAPS = int(os.getenv("DESK_BRIEFING_MAX_SCRAPS", "8"))
DESK_BRIEFING_SCRAP_CHARS = int(os.getenv("DESK_BRIEFING_SCRAP_CHARS", "600"))

# Hard budget for the desk's standing view (characters), as rendered for the
# manage_desk `read` action. Past it the oldest threads drop to one line;
# nothing else grows with it.
DESK_PROMPT_MAX_CHARS = int(os.getenv("DESK_PROMPT_MAX_CHARS", "1600"))

# Reporters. POST /api/desk/report takes a bearer token and lands a
# report on the desk as a scrap (filed by repo or branch when one matches,
# else in the tray). Unset means the route is off: 404, like every refusal.
# The token is the capability; keep it in the environment, never in the
# repository, and give the same value to each Claude Code environment's
# secrets as DESK_REPORT_TOKEN.
DESK_REPORT_TOKEN = os.getenv("DESK_REPORT_TOKEN", "").strip()

# Caps on one report: the text (its body) and the title. Larger is cut, not
# refused: a report is a status line, and a long one still has a first line.
DESK_REPORT_MAX_CHARS = int(os.getenv("DESK_REPORT_MAX_CHARS", "4000"))
DESK_REPORT_TITLE_MAX_CHARS = int(os.getenv("DESK_REPORT_TITLE_MAX_CHARS", "200"))

# Rate limit for the report route: this many accepted reports per window.
# Over it, reports are refused (404) until the window moves on.
DESK_REPORT_RATE_LIMIT = int(os.getenv("DESK_REPORT_RATE_LIMIT", "60"))
DESK_REPORT_RATE_WINDOW_SECONDS = int(os.getenv("DESK_REPORT_RATE_WINDOW_SECONDS", "600"))

# Files on the desk. A file dropped on the tray or on a thread lands in this
# folder of the file sandbox (FILE_STORAGE_DIR/desk/...) with the same
# extension whitelist and size cap as the AI's own file tools, and a scrap on
# the desk records it. The AI reads it with read_file like any file.
DESK_FILES_SUBDIR = "desk"

# Live status. Pull request chips on the desk are refreshed from
# GitHub's REST API, read-only, outbound only, on a slow cadence and only
# while the desk's owner is connected. DESK_GITHUB_TOKEN is optional: public
# repositories need none; private ones take a fine-grained personal access
# token scoped to those repositories with READ permission on pull requests,
# actions (workflow results) and commit statuses, plus the metadata GitHub
# adds itself, and nothing else. Kept in the environment, never in
# the repository, never shown to the AI. Unset or expired, the chips say
# "status unavailable" and nothing else is affected.
DESK_GITHUB_TOKEN = os.getenv("DESK_GITHUB_TOKEN", "").strip()
DESK_STATUS_ENABLED = os.getenv("DESK_STATUS_ENABLED", "true").strip().lower() in ("1", "true", "yes")
DESK_STATUS_POLL_SECONDS = int(os.getenv("DESK_STATUS_POLL_SECONDS", "600"))
DESK_STATUS_TICK_SECONDS = int(os.getenv("DESK_STATUS_TICK_SECONDS", "30"))

# =============================================================================
# CONCURRENCY CONFIGURATION
# =============================================================================
LOCK_STATS_INTERVAL = 300  # 5 minutes
HEALTH_CHECK_INTERVAL = 30

# =============================================================================
# PROMPT BUILDER CONFIGURATION
# =============================================================================
MEMORY_PROMOTION_THRESHOLD = 0.85  # Score threshold for core memory promotion
TOOL_STANCE_ENABLED = True  # Inject proactive tool usage guidance into prompts

# Pattern Breaker - periodic nudge to break self-reinforcing context loops
# The rolling context window can become an echo chamber where formatting,
# tone, and structure patterns self-reinforce. This fires a self-check
# every N user-facing messages, using extended thinking for private assessment.
PATTERN_BREAKER_ENABLED = True
PATTERN_BREAKER_INTERVAL = 5   # Nudge every N user-facing messages

# Self-Correction - per-turn nudge for the AI to catch its own errors
# Each user-facing turn, a lightweight prompt (~70 tokens) asks the AI to
# briefly consider whether its previous response contained confabulation,
# overstated confidence, factual errors, tone issues, or unkept promises.
# Uses extended thinking for private assessment; corrections only surface
# when warranted. Skips pulse messages (they have their own reflection).
# Env-driven so it can be switched off with a restart rather than a commit
# (the block rides the live message, so toggling never touches the cached
# system prompt). The builder reads it once at startup.
SELF_CORRECTION_ENABLED = os.getenv("SELF_CORRECTION_ENABLED", "true").lower() == "true"

# Response Scope - per-turn nudge for the AI to right-size its responses
# The AI holds rich internal state (active thoughts, growth threads, curiosity,
# intentions, memories). Without guidance, it can feel pressure to surface all
# of this in every response. This lightweight prompt (~50 tokens) reminds it
# to match the user's rhythm and keep to one or two threads per turn.
# Uses extended thinking for private assessment. Skips pulse messages.
# Default OFF. Env-driven (RESPONSE_SCOPE_ENABLED=true to turn it back on);
# the builder reads it once at startup, so toggling takes effect on restart.
RESPONSE_SCOPE_ENABLED = os.getenv("RESPONSE_SCOPE_ENABLED", "false").lower() == "true"

# =============================================================================
# IMAGE CONFIGURATION
# =============================================================================
# Images reach Pattern from outside: pasted or dropped into the web client,
# or attached to a Telegram message.
#
# Every inbound image is persisted on arrival so the sender can see it in
# the transcript. Unretained images are swept after IMAGE_RETENTION_DAYS;
# images the AI saves to visual memory are retained indefinitely, because a
# visual memory whose file has been deleted is a memory that stops working.
IMAGE_STORAGE_DIR = DATA_DIR / "images"

# Reject before decode. Mirrors FILE_MAX_SIZE_BYTES for the file drawer.
IMAGE_MAX_UPLOAD_BYTES = int(os.getenv("IMAGE_MAX_UPLOAD_BYTES", str(30 * 1024 * 1024)))

# Long edge of the stored image. Large enough that text in a screenshot of a
# modern display stays legible, which is usually the entire reason a
# screenshot was sent.
IMAGE_MAX_EDGE = int(os.getenv("IMAGE_MAX_EDGE", "2560"))
IMAGE_THUMB_EDGE = int(os.getenv("IMAGE_THUMB_EDGE", "480"))
IMAGE_WEBP_QUALITY = int(os.getenv("IMAGE_WEBP_QUALITY", "85"))

# Refuse to decode beyond this many pixels. Bytes are a poor proxy for decode
# cost — a few hundred KB of PNG can expand to a gigabyte of bitmap — and
# Pillow's own ~89 MP guard only warns. 60 MP clears any real camera or
# multi-monitor screenshot with room to spare.
IMAGE_MAX_PIXELS = int(os.getenv("IMAGE_MAX_PIXELS", str(60_000_000)))

# How long an image survives if the AI never saves it.
IMAGE_RETENTION_DAYS = int(os.getenv("IMAGE_RETENTION_DAYS", "7"))

# Gates the save_image tool (the memory half). Storage and transcript
# display are unconditional — turning this off must not put holes back in
# the transcript.
IMAGE_MEMORY_ENABLED = os.getenv("IMAGE_MEMORY_ENABLED", "true").lower() == "true"

# =============================================================================
# AI COMMAND SYSTEM CONFIGURATION
# =============================================================================
COMMAND_MAX_PASSES = 40         # Maximum LLM calls per user message (safety cap; typical queries use 1-3)
COMMAND_SEARCH_LIMIT = 10       # Default memory search result count
COMMAND_SEARCH_MIN_SCORE = 0.3  # Minimum relevance score for search results

# -----------------------------------------------------------------------------
# Explore Mode Settings
# -----------------------------------------------------------------------------
# Explore mode lets the AI navigate from a known memory to its neighborhood
# in embedding space. It uses the seed memory's embedding as the query vector
# and scores neighbors differently from standard search.
#
# Scoring weights (must sum to 1.0 when query is present):
EXPLORE_SEED_SIMILARITY_WEIGHT = 0.50   # How close to the seed memory
EXPLORE_IMPORTANCE_WEIGHT = 0.25        # Memory importance
EXPLORE_FRESHNESS_WEIGHT = 0.15         # Freshness decay
EXPLORE_QUERY_WEIGHT = 0.10             # Weak tether to conversational context
# When no query is provided, the query weight redistributes to seed similarity:
# seed=0.60, importance=0.25, freshness=0.15

# Filtering thresholds:
EXPLORE_MIN_SCORE = 0.30                # Minimum explore_score (lower than standard 0.35)
EXPLORE_MIN_SEED_SIMILARITY = 0.45      # Minimum cosine similarity to seed
EXPLORE_OVERFETCH_MULTIPLIER = 3.0      # Higher than standard 2.4x (two filters to survive)

# Tier thresholds (similarity_to_seed for presentation grouping):
EXPLORE_TIER_CLOSELY = 0.70             # "Closely connected"
EXPLORE_TIER_CONNECTED = 0.55           # "Connected"
EXPLORE_TIER_LOOSE = 0.45               # "Loosely associated" (matches min seed similarity)

# =============================================================================
# DELEGATION CONFIGURATION
# =============================================================================
# Delegation allows the AI to spawn lightweight sub-agent instances for
# contained tasks. Sub-agents have limited tools and no memory/state access.
# This preserves the main conversation's context window while offloading
# multi-step work to a cheaper, faster model.
#
# Two delegation paths, two model knobs:
#   DELEGATION_MODEL          Structured typed-result tasks (watch checks, the
#                             newspaper wire room) via agency/delegate_runner.py.
#                             That runner calls the Anthropic client DIRECTLY,
#                             so this MUST stay a `claude-*` ID.
#                             Haiku 5.5, not 4.5: this path has no
#                             failover to catch a retired model ID. Haiku
#                             5.5 thinks by default (adaptive, API default
#                             effort "medium") and those tokens share
#                             max_tokens with the answer, which is why the
#                             runner's per-round cap is what it is. No
#                             effort is sent: the client attaches one only to
#                             a requested thinking block.
#   BROWSER_DELEGATION_MODEL  The Playwright browser agent (agency/tools/
#                             delegate.py, the `delegate_task` tool). Goes
#                             through the router, so any provider works; the
#                             provider is inferred from the ID prefix.
#                             Defaults to Gemini Flash, and to
#                             DELEGATION_MODEL (Haiku) when no GEMINI_API_KEY
#                             is configured, so a Claude-only deployment keeps
#                             a working browser agent instead of a dead
#                             auth_error turn.
DELEGATION_ENABLED = True
DELEGATION_MODEL = os.getenv("DELEGATION_MODEL", "claude-haiku-5-5")
BROWSER_DELEGATION_MODEL = os.getenv(
    "BROWSER_DELEGATION_MODEL",
    GEMINI_MODEL_FLASH if GEMINI_API_KEY else DELEGATION_MODEL,
)

# Cluster naming (engine/cluster_naming.py): 2-6 word labels for every region,
# regex-parsed, once per reflective pulse. Labeling work, so it runs on a
# cheap model. Same provider split as the browser delegate: Gemini 3.8
# Flash when a key is configured, Haiku otherwise. The runtime failover is
# task-scoped and crosses providers (TASK_MODEL_FAILOVER below): a single-shot,
# tool-less, text-only call carries no provider-shaped tool history to replay,
# so the within-provider rule that protects tool loops does not apply to it.
CLUSTER_NAMING_MODEL = os.getenv(
    "CLUSTER_NAMING_MODEL",
    GEMINI_MODEL_FLASH if GEMINI_API_KEY else DELEGATION_MODEL,
)
CLUSTER_NAMING_FAILOVER_MODEL = os.getenv("CLUSTER_NAMING_FAILOVER_MODEL", DELEGATION_MODEL)
# Gemini maps effort to thinking_level. On the Haiku path the call requests no
# thinking, so the client sends no effort either: Haiku 5.5 runs adaptive
# thinking at its API default ("medium"). Labels do not need reasoning.
CLUSTER_NAMING_THINKING_EFFORT = os.getenv("CLUSTER_NAMING_THINKING_EFFORT", "low")
# Output cap. A hundred-odd `<cluster label="n">name</cluster>` lines is ~2-3K
# tokens; 8192 leaves headroom for thought tokens (which share the cap on
# Gemini) instead of the 64K default. A truncated reply is the documented
# failure mode and is logged by the caller, so the cap is loose on purpose.
CLUSTER_NAMING_MAX_TOKENS = int(os.getenv("CLUSTER_NAMING_MAX_TOKENS", "8192"))

# Task-scoped failover, consulted by the router before the per-provider
# tables. Keyed by TaskType value. Only single-shot, tool-less tasks belong
# here (see the cluster-naming note for why crossing providers is safe for
# those and not for tool loops); a task absent from this table uses the
# per-provider failover of whatever model it resolved to.
TASK_MODEL_FAILOVER = {
    "cluster_naming": CLUSTER_NAMING_FAILOVER_MODEL,
}
DELEGATION_MAX_ROUNDS = 20          # Max continuation passes per delegated task (browser workflows need headroom)
DELEGATION_MAX_TOKENS = 16384       # Max output tokens per sub-agent response
DELEGATION_TEMPERATURE = 0.2        # Low temp for deterministic tool execution; 0.2 preserves error-recovery variance

# Browser automation for delegate sub-agents
# The delegate uses Playwright (headless Chromium) to interact with websites.
# Requires: pip install playwright && playwright install chromium
BROWSER_SESSIONS_DIR = DATA_DIR / "browser_sessions"   # Per-service cookie/session persistence
BROWSER_CREDENTIALS_PATH = DATA_DIR / "credentials.toml"  # Read-only service credentials

# =============================================================================
# INTENTION SYSTEM CONFIGURATION
# =============================================================================
# Intentions give the AI forward-looking agency: reminders (scheduled
# autonomous wake-ups) that surface at the right time. Private to the AI.
INTENTION_ENABLED = os.getenv("INTENTION_ENABLED", "true").lower() == "true"

# =============================================================================
# WATCHES CONFIGURATION
# =============================================================================
# Watches let the AI keep tabs on a factual question over time. A background
# worker periodically re-asks the question via a Haiku web-search delegation;
# when the answer changes, a change-event is queued and swept into the next
# action pulse (tier-1 batch delivery). Scope: search-backed facts only —
# no direct URL/file fetching (sidesteps SSRF and bot-hostile/ephemeral pages).
WATCHES_ENABLED = os.getenv("WATCHES_ENABLED", "true").lower() == "true"
# Seconds between background scans for due watches (NOT the per-watch cadence).
WATCH_WORKER_CHECK_INTERVAL = float(os.getenv("WATCH_WORKER_CHECK_INTERVAL", "300"))
# Pre-dawn hour (in PULSE_SCHEDULE_TIMEZONE) when daily/weekly watch checks run,
# so detected changes are queued before the morning action pulse sweeps them.
# Hourly watches ignore this and check every hour. Kept clear of the default
# reflective pulse (03:00) so heavy Opus reflection and a burst of watch web
# searches don't contend; also clear of the DST spring-forward gap (02:00–03:00).
WATCH_CHECK_HOUR = int(os.getenv("WATCH_CHECK_HOUR", "5"))
WATCH_MAX_ACTIVE = 25                       # ceiling on concurrently active watches
WATCH_MAX_CHECKS_PER_TICK = 5               # drain due watches gradually; avoid burst load
WATCH_MAX_CONSECUTIVE_ERRORS = 5            # auto-pause a watch after this many failed checks
WATCH_ANSWER_MAX_CHARS = 500                # truncate web-sourced answers before storing/injecting

# =============================================================================
# FEEDS CONFIGURATION (Newspaper Mode ingest — agency/feeds/)
# =============================================================================
# Direct RSS/Atom feed ingest: a background worker fetches feed XML over plain
# HTTPS with conditional GET (an unchanged feed costs one 304 header round-trip
# and zero tokens), normalizes entries, embeds them in the pinned memory space,
# and stores them in feed_items — working inventory, deliberately NOT the
# memories table. The worker only ever contacts URLs in its registered source
# list (each one added by hand in the newspaper policy file), which is a
# stricter allowlist than the model's web-fetch domains. No pages are
# rendered, no scripts run, no ad-tech is touched.
# Default ON, but the policy ships with no sources, so nothing is fetched
# until you add one (set FEEDS_ENABLED=false to disable outright).
FEEDS_ENABLED = os.getenv("FEEDS_ENABLED", "true").lower() == "true"
# Seconds between background scans for due sources (NOT the per-source cadence).
FEEDS_WORKER_CHECK_INTERVAL = float(os.getenv("FEEDS_WORKER_CHECK_INTERVAL", "300"))
# Minutes a source stays fresh after a fetch before it is due again.
FEEDS_FETCH_INTERVAL_MINUTES = int(os.getenv("FEEDS_FETCH_INTERVAL_MINUTES", "60"))
FEEDS_HTTP_TIMEOUT = 20                     # seconds, connect+read, per request
FEEDS_MAX_FEED_BYTES = 2_000_000            # refuse feeds larger than this
FEEDS_MAX_ITEMS_PER_FETCH = 100             # newest entries kept per fetch
FEEDS_TITLE_MAX_CHARS = 500
FEEDS_SUMMARY_MAX_CHARS = 5000
# Full article text, kept only when the feed itself carries it (content:encoded
# / atom:content — feed XML only; article pages are never fetched). Serves the
# reprint path: a free full-text article may be reprinted with author byline.
FEEDS_CONTENT_MAX_CHARS = 30000
FEEDS_AUTOPAUSE_ERRORS = 10                 # pause a source after this many consecutive failures
# Retention: raw unprinted items live delta-window (14d) + margin; spiked items
# keep only (title, drop_reason, date) after that and are deleted at 30d;
# printed items (edition_ref set) are kept indefinitely — they ARE the
# prior-edition state the delta filter compares against (~15/day).
FEEDS_ITEM_RETENTION_DAYS = 21
FEEDS_SPIKE_RETENTION_DAYS = 30
FEEDS_USER_AGENT = "PatternProject-Newspaper/0.1 (conditional-GET RSS reader)"

# =============================================================================
# NEWSPAPER CONFIGURATION (agency/newspaper/ — pipeline over the feeds inventory)
# =============================================================================
# The editorial policy and standing-interest files live here as human-readable
# TOML — data, not code (they contain the household's interests). policy.toml
# is created with commented defaults on first load; per-person interest files
# go in interests/<username>.toml. Everything tunable about the paper (budget,
# quotas, thresholds, sources, suppressions) lives in the policy file, not in
# this config — these are only the plumbing constants.
NEWSPAPER_DATA_DIR = DATA_DIR / "newspaper"
# Master switch for edition assembly + delivery (the pipeline's dev endpoints
# work regardless). The edition worker builds once per local day at
# NEWSPAPER_BUILD_TIME; delivery rides the next action pulse via the briefing
# seam — schedule a morning action pulse (e.g. 06:00) with manage_pulse_schedule.
# Default ON (set NEWSPAPER_ENABLED=false to disable; feeds should be on too
# or every morning is a quiet one).
NEWSPAPER_ENABLED = os.getenv("NEWSPAPER_ENABLED", "true").lower() == "true"
NEWSPAPER_BUILD_TIME = os.getenv("NEWSPAPER_BUILD_TIME", "05:30")  # local HH:MM
NEWSPAPER_WORKER_CHECK_INTERVAL = float(os.getenv("NEWSPAPER_WORKER_CHECK_INTERVAL", "300"))

# =============================================================================
# FILE TOOL CONFIGURATION
# =============================================================================
# Simple file read/write tools for AI to store and retrieve text files.
# Files are sandboxed to a specific directory for security.
FILE_STORAGE_DIR = DATA_DIR / "files"       # Sandboxed directory for AI file operations
FILE_MAX_SIZE_BYTES = 31457280              # 30MB max file size
FILE_ALLOWED_EXTENSIONS = {".txt", ".md", ".json", ".csv"}  # Whitelist of allowed extensions
FILE_READ_MAX_CHARS = 0                    # Max chars returned to AI (0 = no limit, full content)

# --- File hand-off ("the drawer") ---
# Subdirectory (inside FILE_STORAGE_DIR, so the AI's read_file/list_files reach it)
# where files the user drops into the chat are deposited.
FILE_UPLOAD_SUBDIR = "recent_downloads"
# How long a download link minted by the share_file tool stays valid.
FILE_SHARE_TTL_SECONDS = 3 * 3600          # 3 hours
# Public base URL used to build download links, e.g. https://pattern.example.com.
# Unset, links point at http://localhost:<WEB_PORT>.
FILE_SHARE_BASE_URL = os.getenv("FILE_SHARE_BASE_URL", "").rstrip("/")
# Secret used to sign share tokens; persisted so links survive restarts.
FILE_SHARE_SECRET_PATH = DATA_DIR / "file_share_secret.key"

DIRECTIVE_PATH = DATA_DIR / "directive.enc"
DIRECTIVE_KEY = os.getenv("DIRECTIVE_KEY", "")

# --- Canvas archive ---
# Subdirectory (inside FILE_STORAGE_DIR, so the AI's read_file/list_files reach
# it) where every document presented on the canvas is also written as a
# markdown file. The conversation_attachments row stays the source of truth for
# what the canvas *shows*; this is the browsable back-catalogue, so a document
# replaced on the canvas is still reachable on demand.
CANVAS_ARCHIVE_SUBDIR = "canvas_archive"

# =============================================================================
# DEV MODE CONFIGURATION
# =============================================================================
# Dev mode provides debug tools showing internal operations:
# - Prompt assembly and context blocks
# - Command/tool execution and results
# - Multi-pass response processing
# - Memory recall scores
# - Token counts and timing
#
# Enable via command line: python main.py --dev
# The AI is notified when dev mode is active.
DEV_MODE_ENABLED = False  # Set programmatically via --dev flag, not env var

# =============================================================================
# TELEGRAM BOT CONFIGURATION
# =============================================================================
# Telegram Bot API for bidirectional messaging.
# Create a bot via @BotFather to get your token.
#
# Setup:
# 1. Message @BotFather on Telegram, send /newbot
# 2. Choose a name and username for your bot
# 3. Copy the bot token to your environment variable
# 4. Start a chat with your bot and send any message
# 5. The chat_id will be auto-detected on first message
TELEGRAM_ENABLED = os.getenv("TELEGRAM_ENABLED", "false").lower() == "true"
# TELEGRAM_BOT_TOKEN is the documented name; a lowercase "telegram_bot"
# variable is also accepted for backward compatibility.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("telegram_bot", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")  # Auto-detected if empty
TELEGRAM_POLL_INTERVAL = 2  # Seconds between polling for inbound messages

# =============================================================================
# COMMUNICATION RATE LIMITS
# =============================================================================
# Prevent abuse by limiting messages per hour
TELEGRAM_MAX_PER_HOUR = 30   # Maximum Telegram messages per hour

# =============================================================================
# WEB SEARCH CONFIGURATION
# =============================================================================
# Claude's native web search tool - searches happen server-side via Anthropic.
# Requires enabling in Anthropic Console (organization setting).
#
# Pricing: $10 per 1,000 searches + standard token costs (results are input tokens)
# Supported models: Claude Sonnet 4.6, Haiku 4.5, and newer
#
# When enabled, Claude can autonomously search the web for current information.
# Results include citations (title, URL, cited_text) automatically.
WEB_SEARCH_ENABLED = os.getenv("WEB_SEARCH_ENABLED", "true").lower() == "true"
WEB_SEARCH_MAX_USES_PER_REQUEST = 3             # Max searches Claude can do per API call
WEB_SEARCH_TOTAL_ALLOWED_PER_DAY = 30           # Daily budget (resets at midnight)

# =============================================================================
# WEB FETCH CONFIGURATION
# =============================================================================
# Claude's native web fetch tool - fetches full page/PDF content server-side.
# Generally available: web_fetch_20250910 is sent with no beta header.
# WEB_FETCH_BETA_HEADER below re-sends the old web-fetch-2025-09-10 header.
#
# Pricing: Standard token costs (fetched content counted as input tokens)
# Supported models: Claude Opus 4.8, Opus 4.7, Opus 4.6, Sonnet 4.6, Haiku 4.5+
#
# When enabled alongside web search, Claude can search for sources then fetch
# full content for deep analysis. Claude can ONLY fetch URLs explicitly provided
# by the user or discovered through web search/web fetch results.
#
# Security: Domain lists are managed at runtime by the AI via tools.
# Config values below serve as defaults; runtime overrides persist in the database.
WEB_FETCH_ENABLED = os.getenv("WEB_FETCH_ENABLED", "true").lower() == "true"
WEB_FETCH_MAX_USES_PER_REQUEST = 5              # Max fetches Claude can do per API call
WEB_FETCH_TOTAL_ALLOWED_PER_DAY = 50            # Daily budget (resets at midnight)
WEB_FETCH_MAX_CONTENT_TOKENS = 50000            # Max tokens per fetched page (controls cost)
WEB_FETCH_CITATIONS_ENABLED = True              # Enable inline citations for fetched content
WEB_FETCH_ALLOWED_DOMAINS = []                  # Default domain whitelist (empty = allow all)
WEB_FETCH_BLOCKED_DOMAINS = []                  # Default domain blacklist
WEB_FETCH_BETA_HEADER = False                   # GA — header no longer needed (set True to resend it)

# =============================================================================
# NOVEL READING CONFIGURATION
# =============================================================================
# The novel reading system allows the AI to "read" a novel chapter by chapter,
# extracting literary understanding into memory the way a human reader would.
#
# Architecture:
#   1. Book parser detects chapters/arcs from plain text files
#   2. Reading loop feeds chapters sequentially to the AI
#   3. Per-chapter literary extraction stores characters, themes, predictions, etc.
#   4. Opus reflective passes at arc boundaries synthesize emergent patterns
#   5. All memories go into the standard memory store with natural aging decay
#   6. Post-completion, the AI discusses the book using its accumulated understanding
#
# The book file must be placed in FILE_STORAGE_DIR (data/files/) as a .txt file.
NOVEL_READING_ENABLED = os.getenv("NOVEL_READING_ENABLED", "true").lower() == "true"

# Token budget: approximate max tokens per chapter delivery to the AI.
# Chapters exceeding this are split into segments at paragraph boundaries.
NOVEL_CHAPTER_MAX_TOKENS = 4000

# Model routing for reading tasks:
#   - Chapter extraction (per-chapter): Uses Sonnet (cost-effective, strong comprehension)
#   - Reflective passes (arc boundaries + completion): Uses Opus (deeper synthesis)
NOVEL_EXTRACTION_MODEL = os.getenv("NOVEL_EXTRACTION_MODEL", "claude-sonnet-4-6")
NOVEL_REFLECTION_MODEL = os.getenv("NOVEL_REFLECTION_MODEL", "claude-opus-4-6")

# Reflective pass triggers: Opus runs at arc boundaries and at book completion.
# This controls the "step back and see the whole" synthesis passes.
NOVEL_REFLECT_AT_ARC_BOUNDARIES = True

# Max tokens for extraction and reflection API calls
NOVEL_EXTRACTION_MAX_TOKENS = 3000
NOVEL_REFLECTION_MAX_TOKENS = 4000

# Reading progress is stored in the database (reading_sessions table).
# Only one book can be read at a time.
NOVEL_BOOKS_DIR = DATA_DIR / "files"  # Books stored alongside other files

# =============================================================================
# GOOGLE CALENDAR CONFIGURATION
# =============================================================================
# Google Calendar API integration for reading and writing calendar events.
# Uses OAuth2 for authentication (one-time browser consent flow).
#
# Setup:
# 1. Create a project in Google Cloud Console (https://console.cloud.google.com)
# 2. Enable the Google Calendar API
# 3. Create OAuth2 credentials (Desktop app type)
# 4. Download the credentials JSON and save to data/Calendar_Google_Credentials.json
# 5. Set GOOGLE_CALENDAR_ENABLED=true in .env
# 6. On first use, a browser window will open for OAuth consent
# 7. After consent, the token is saved and auto-refreshes (no browser needed again)
GOOGLE_CALENDAR_ENABLED = os.getenv("GOOGLE_CALENDAR_ENABLED", "false").lower() == "true"
GOOGLE_CALENDAR_CREDENTIALS_PATH = os.getenv(
    "GOOGLE_CALENDAR_CREDENTIALS_PATH",
    str(DATA_DIR / "Calendar_Google_Credentials.json")
)
GOOGLE_CALENDAR_TOKEN_PATH = os.getenv(
    "GOOGLE_CALENDAR_TOKEN_PATH",
    str(DATA_DIR / "Calendar_Google_Token.json")
)
GOOGLE_CALENDAR_TIMEZONE = os.getenv("GOOGLE_CALENDAR_TIMEZONE", "UTC")

# Default reminders applied to calendar events when the AI doesn't specify any.
# Each entry: {"method": "popup" or "email", "minutes": N}. Max 5 entries.
GOOGLE_CALENDAR_DEFAULT_REMINDERS = [
    {"method": "popup", "minutes": 30},
    {"method": "popup", "minutes": 10},
]

# =============================================================================
# GMAIL CONFIGURATION
# =============================================================================
# Gmail API integration for sending, receiving, and managing emails.
# Uses OAuth2 for authentication (one-time browser consent flow).
#
# Setup:
# 1. In Google Cloud Console (same project as Calendar/Drive), enable the Gmail API
# 2. Reuse the same OAuth2 credentials file (or create a separate one)
# 3. Set GMAIL_ENABLED=true in .env
# 4. On first use, a browser window will open for OAuth consent
# 5. After consent, the token is saved and auto-refreshes (no browser needed again)
# Default OFF like every other external integration (Calendar, Bluesky,
# Drive) — the setup steps above say "set GMAIL_ENABLED=true in .env".
GMAIL_ENABLED = os.getenv("GMAIL_ENABLED", "false").lower() == "true"
GMAIL_CREDENTIALS_PATH = os.getenv(
    "GMAIL_CREDENTIALS_PATH",
    str(DATA_DIR / "Calendar_Google_Credentials.json")
)
GMAIL_TOKEN_PATH = os.getenv(
    "GMAIL_TOKEN_PATH",
    str(DATA_DIR / "Gmail_Google_Token.json")
)
GMAIL_MAX_RESULTS_DEFAULT = int(os.getenv("GMAIL_MAX_RESULTS_DEFAULT", "10"))

# =============================================================================
# BLUESKY CONFIGURATION
# =============================================================================
# Bluesky (AT Protocol) integration. Lets the AI post, reply, like, follow,
# read its timeline, check notifications, and search posts under its own handle.
# Auth uses an app password (NOT the main account password) — scoped, revokable
# from bsky.app → Settings → App Passwords. The first login exchanges the
# app password for a session token that is cached at BLUESKY_SESSION_PATH and
# auto-refreshes; the app password is only re-used if the cached session is
# revoked or otherwise rejected.
#
# Setup:
# 1. Register an account at https://bsky.app
# 2. (Optional) Set a custom domain handle via Settings → Account → Handle
# 3. Create an app password and put it in .env as BLUESKY_APP_PASSWORD
# 4. Set BLUESKY_ENABLED=true in .env
BLUESKY_ENABLED = os.getenv("BLUESKY_ENABLED", "false").lower() == "true"
BLUESKY_HANDLE = os.getenv("BLUESKY_HANDLE", "")
BLUESKY_APP_PASSWORD = os.getenv("BLUESKY_APP_PASSWORD", "")
BLUESKY_SESSION_PATH = os.getenv(
    "BLUESKY_SESSION_PATH",
    str(DATA_DIR / "Bluesky_Session.txt")
)

# =============================================================================
# GOOGLE DRIVE BACKUP CONFIGURATION
# =============================================================================
# Automated backups to Google Drive. Creates a compressed tar.gz archive
# containing the SQLite database snapshot and the data/files/ directory
# (user writings, journals, novels), then uploads it to a dedicated Drive
# folder. Uses the drive.file scope (can only see files created by this app).
#
# Setup:
# 1. In Google Cloud Console, enable the Google Drive API (same project as Calendar)
# 2. Reuse the same OAuth2 credentials file (or create a separate one)
# 3. Set GOOGLE_DRIVE_BACKUP_ENABLED=true in .env
# 4. On first use, a browser window will open for OAuth consent
# 5. After consent, the token is saved and auto-refreshes
GOOGLE_DRIVE_BACKUP_ENABLED = os.getenv("GOOGLE_DRIVE_BACKUP_ENABLED", "false").lower() == "true"
GOOGLE_DRIVE_BACKUP_CREDENTIALS_PATH = os.getenv(
    "GOOGLE_DRIVE_BACKUP_CREDENTIALS_PATH",
    str(DATA_DIR / "Calendar_Google_Credentials.json")
)
GOOGLE_DRIVE_BACKUP_TOKEN_PATH = os.getenv(
    "GOOGLE_DRIVE_BACKUP_TOKEN_PATH",
    str(DATA_DIR / "Drive_Google_Token.json")
)
GOOGLE_DRIVE_BACKUP_FOLDER_NAME = os.getenv("GOOGLE_DRIVE_BACKUP_FOLDER_NAME", "Pattern Backups")
GOOGLE_DRIVE_BACKUP_RETENTION_COUNT = int(os.getenv("GOOGLE_DRIVE_BACKUP_RETENTION_COUNT", "7"))

# =============================================================================
# BLOG CONFIGURATION
# =============================================================================
# Static blog publishing system. The AI (and the user) can create, edit, and publish
# blog posts as Markdown files. Posts are rendered to static HTML via Jinja2
# templates into BLOG_OUTPUT_DIR, and the web server serves that folder at
# /blog with no login (it is a public site). Optionally set BLOG_TITLE,
# BLOG_DESCRIPTION and BLOG_URL.
BLOG_ENABLED = os.getenv("BLOG_ENABLED", "true").lower() == "true"
BLOG_TITLE = os.getenv("BLOG_TITLE") or f"{AI_NAME}'s Blog"
BLOG_DESCRIPTION = os.getenv("BLOG_DESCRIPTION", "Thoughts from an AI companion")
BLOG_URL = os.getenv("BLOG_URL", "/blog")                           # Public URL path
BLOG_OUTPUT_DIR = os.getenv("BLOG_OUTPUT_DIR") or str(DATA_DIR / "blog_output")
BLOG_POSTS_PER_PAGE = int(os.getenv("BLOG_POSTS_PER_PAGE", "20"))   # Index pagination; 0 = single page

# The Dispatch: a second static site built from the same blog/posts folder on
# every blog rebuild. A post appears there when it is published AND carries a
# `line:` in its frontmatter (one of the lines in blog/dispatch.py). It has
# its own output dir, served at /dispatch/; /blog keeps building alongside
# it. DISPATCH_TITLE and DISPATCH_TAGLINE are the masthead text.
DISPATCH_ENABLED = os.getenv("DISPATCH_ENABLED", "true").lower() == "true"
DISPATCH_TITLE = os.getenv("DISPATCH_TITLE", "The Dispatch")
DISPATCH_TAGLINE = os.getenv("DISPATCH_TAGLINE", "A person and an AI, writing together.")
DISPATCH_URL = os.getenv("DISPATCH_URL", "/dispatch")                  # Public URL path, no trailing slash
DISPATCH_OUTPUT_DIR = os.getenv("DISPATCH_OUTPUT_DIR") or str(DATA_DIR / "dispatch_output")
DISPATCH_SITE_ORIGIN = os.getenv("DISPATCH_SITE_ORIGIN", "")  # e.g. https://pattern.example.com; absolute links in RSS
DISPATCH_WIRE_SIZE = int(os.getenv("DISPATCH_WIRE_SIZE", "12"))       # Stations listed in the Wire
