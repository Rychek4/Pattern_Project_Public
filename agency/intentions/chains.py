"""
Pattern Project - Reminder chains

A chain is the unit of persistence for a self-scheduling reminder loop.
Such a loop can be built out of create_reminder alone (each pulse does its
work, then creates the next reminder with a rewritten `what`), but the
reminder is the wrong unit for it: a reminder completes on
delivery, so nothing about the loop survives except what the last hop chose
to write into the next reminder's text. The original ask falls out of the
conversation window within a couple of hours, the instruction drifts through
rewrites, and nothing enforces an end.

So: one row that outlives its hops, and reminders become hops that point at
it. Three fields, three mutability rules, and the difference between the
rules is what prevents drift:

  instruction  written once by the user, never a parameter again, rendered
               verbatim into every hop's prompt
  state        the model's, replaced whole each hop under a size cap, and
               shown to the next hop as a belief to verify, not as truth
  expires_at   one absolute timestamp, checked by the harness at fire time

The harness owns everything the model used to be trusted to remember: the
hop count, the timestamps, the one-pending-hop rule (a second next_when in
the same hop REPLACES, never adds, so fan-out is impossible by construction),
expiry, and status.

There is one way out. A chain ends when a hop does not continue, when its
expiry passes, or when its pending hop is dismissed — and every one of those
calls close() here, so the row and its reminder can never disagree about
whether the chain is alive.

There is no log table. A hop's turns are stored in `conversations` with
from_user = 'chain:<id>', so the chain's history is a query over turns that
are already there. The only thing carried forward is the reconstructed
belief in `state`.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from agency.intentions.manager import get_intention_manager, IntentionStatus
from agency.intentions.time_parser import resolve_when, WhenError
from core.temporal import format_exact_moment
from core.database import get_database
from concurrency.db_retry import db_retry
from core.logger import log_info
from concurrency.locks import get_lock_manager


# The state block is the one thing the model rewrites, so it is the one
# thing that can bloat. Roughly the size of a delegate's testimony: enough
# for a watchlist, a few baselines and a channel, not enough for a log.
STATE_MAX_CHARS = 1500

# Prompt rendering of the instruction is verbatim, but a user can paste a
# page; keep the stored instruction bounded so a hop's prompt stays bounded.
INSTRUCTION_MAX_CHARS = 2000


@dataclass
class Chain:
    id: int
    instruction: str
    state: str
    expires_at: datetime
    status: str
    hop_count: int
    outcome: Optional[str]
    created_at: Optional[datetime]
    closed_at: Optional[datetime]
    source_session_id: Optional[int]

    @property
    def is_open(self) -> bool:
        return self.status == "open"

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        return (now or datetime.now()) >= self.expires_at


class ChainError(ValueError):
    """A rule of the chain was violated; the message is for the model."""


def _parse_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


class ChainManager:
    """Every rule about chains lives here. The tool executor, the reminder
    pulse and the intention manager's dismiss path call in; nothing else
    touches the `chains` row."""

    def __init__(self):
        self._lock_manager = get_lock_manager()

    # ── reads ────────────────────────────────────────────────────────────

    @db_retry()
    def get(self, chain_id: int) -> Optional[Chain]:
        with self._lock_manager.acquire("database"):
            rows = get_database().execute(
                "SELECT * FROM chains WHERE id = ?", (chain_id,), fetch=True
            )
        return self._row_to_chain(rows[0]) if rows else None

    @db_retry()
    def get_open(self) -> List[Chain]:
        with self._lock_manager.acquire("database"):
            rows = get_database().execute(
                "SELECT * FROM chains WHERE status = 'open' ORDER BY id ASC",
                fetch=True,
            )
        return [self._row_to_chain(r) for r in rows] if rows else []

    def pending_hop_id(self, chain_id: int) -> Optional[int]:
        """The chain's one pending reminder, if any. Read-only."""
        for i in get_intention_manager().get_pending_intentions():
            if i.chain_id == chain_id:
                return i.id
        return None

    # ── the two verbs ────────────────────────────────────────────────────

    def start(
        self,
        instruction: str,
        when: str,
        expires: str,
        state: Optional[str] = None,
        source_session_id: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Chain:
        """Create the row and its first hop. Raises ChainError with a message
        the model can act on."""
        now = now or datetime.now()
        instruction = (instruction or "").strip()
        state = (state or "").strip()[:STATE_MAX_CHARS]
        if not instruction:
            raise ChainError("A chain needs an instruction: the user's ask, as given.")
        if len(instruction) > INSTRUCTION_MAX_CHARS:
            raise ChainError(
                f"The instruction is {len(instruction)} characters; keep it under "
                f"{INSTRUCTION_MAX_CHARS}. Quote the ask, don't paste the conversation."
            )

        first_at = self._parse_future_time(when, now, what="when")
        expires_at = self._parse_future_time(expires, now, what="expires")
        if expires_at <= first_at:
            raise ChainError(
                f"expires ({format_exact_moment(expires_at)}) must be after the first hop "
                f"({format_exact_moment(first_at)}); a chain that expires before it fires "
                f"would do nothing."
            )

        with self._lock_manager.acquire("database"):
            db = get_database()
            db.execute(
                """
                INSERT INTO chains
                (instruction, state, expires_at, status, hop_count, created_at,
                 source_session_id)
                VALUES (?, ?, ?, 'open', 0, ?, ?)
                """,
                (instruction, state, expires_at.isoformat(), now.isoformat(), source_session_id),
            )
            rows = db.execute("SELECT id FROM chains ORDER BY id DESC LIMIT 1", fetch=True)
            chain_id = rows[0]["id"]

        self._schedule_hop(chain_id, first_at, instruction, source_session_id)
        log_info(f"Chain {chain_id} started; first hop at {first_at:%H:%M}, "
                 f"expires {expires_at:%a %H:%M}", prefix="⛓")
        return self.get(chain_id)

    def continue_chain(
        self,
        chain_id: int,
        state: Optional[str],
        next_when: Optional[str],
        now: Optional[datetime] = None,
    ) -> str:
        """The whole of a hop's bookkeeping, in one call. Stores the state
        (capped), and either schedules exactly one successor or closes the
        chain. Returns a sentence for the model."""
        now = now or datetime.now()
        chain = self.get(chain_id)
        if chain is None:
            raise ChainError(f"There is no chain {chain_id}.")
        if not chain.is_open:
            raise ChainError(
                f"Chain {chain_id} is already closed ({chain.outcome or 'no outcome recorded'})."
            )

        state = (state or "").strip()
        note = ""
        if len(state) > STATE_MAX_CHARS:
            state = state[:STATE_MAX_CHARS]
            note = (f" State was cut to {STATE_MAX_CHARS} characters; keep it to the "
                    f"watchlist, baselines and anything the next hop must not rediscover.")
        self._store_state(chain_id, state)

        if not next_when or not next_when.strip():
            self.close(chain_id, outcome=f"finished after hop {chain.hop_count}")
            return f"Chain {chain_id} closed: nothing left to do.{note}"

        if chain.is_expired(now):
            self.close(chain_id, outcome=f"expired after hop {chain.hop_count}")
            return (f"Chain {chain_id} has passed its expiry "
                    f"({format_exact_moment(chain.expires_at)}) and is now closed; no "
                    f"successor was scheduled.{note}")

        next_at = self._parse_future_time(next_when, now, what="next_when")
        if next_at >= chain.expires_at:
            self.close(chain_id, outcome=f"expired after hop {chain.hop_count}")
            return (f"next_when ({format_exact_moment(next_at)}) is past the chain's expiry "
                    f"({format_exact_moment(chain.expires_at)}); chain {chain_id} is closed "
                    f"instead. Start a new chain if the user wants more.{note}")

        # One pending hop per chain. A second continue in the same hop
        # replaces the first; it never adds a sibling.
        replaced = ""
        earlier = self.pending_hop_id(chain_id)
        if earlier is not None:
            get_intention_manager().dismiss_intention(earlier, close_chain=False)
            replaced = f" (replaced the hop already pending, I-{earlier})"

        hop_id = self._schedule_hop(chain_id, next_at, chain.instruction, chain.source_session_id)
        hop_n = chain.hop_count + 1
        log_info(f"Chain {chain_id}: hop {hop_n} scheduled for {next_at:%a %H:%M} (I-{hop_id})",
                 prefix="⛓")
        return (f"Chain {chain_id}: state saved; hop {hop_n} will fire "
                f"{format_exact_moment(next_at)} as I-{hop_id}{replaced}.{note}")

    # ── the one way out ──────────────────────────────────────────────────

    def close(self, chain_id: int, outcome: str) -> bool:
        """Close a chain and dismiss its pending hop, if any. Idempotent.
        The single door: every end path comes through here."""
        chain = self.get(chain_id)
        if chain is None or not chain.is_open:
            return False

        with self._lock_manager.acquire("database"):
            with get_database().get_connection() as conn:
                conn.execute(
                    """
                    UPDATE chains SET status = 'closed', closed_at = ?, outcome = ?
                    WHERE id = ? AND status = 'open'
                    """,
                    (datetime.now().isoformat(), outcome, chain_id),
                )

        pending = self.pending_hop_id(chain_id)
        if pending is not None:
            get_intention_manager().dismiss_intention(pending, close_chain=False)

        log_info(f"Chain {chain_id} closed: {outcome}", prefix="⛓")
        return True

    def after_hop(self, chain_ids: List[int]) -> None:
        """Called by the reminder pulse once a hop's turn has completed. A
        hop that did not continue has ended its chain; make that true in
        the row rather than leaving a chain open with nothing scheduled."""
        for chain_id in chain_ids:
            chain = self.get(chain_id)
            if chain is None or not chain.is_open:
                continue
            if self.pending_hop_id(chain_id) is None:
                self.close(chain_id, outcome=f"hop {chain.hop_count} ended without continuing")

    # ── what a hop sees ──────────────────────────────────────────────────

    def render_for_pulse(self, chain: Chain, now: Optional[datetime] = None) -> str:
        """The chain's block in a hop's reminder pulse prompt. Rendered from
        the row, so nothing a hop needs to stay on task depends on what the
        conversation window has kept."""
        now = now or datetime.now()
        lines = [f"CHAIN {chain.id} · HOP {chain.hop_count}"]
        lines.append("INSTRUCTION (as given — do not restate it):")
        for line in chain.instruction.splitlines() or [""]:
            lines.append(f"  {line}")
        if chain.is_expired(now):
            lines.append(f"EXPIRED at {format_exact_moment(chain.expires_at)}. This is the final hop: "
                         f"wrap up and report. chain_continue will not schedule a successor.")
        else:
            left = chain.expires_at - now
            hours, rem = divmod(int(left.total_seconds()), 3600)
            lines.append(f"EXPIRES {format_exact_moment(chain.expires_at)} ({hours}h {rem // 60}m left)")
        if chain.state:
            lines.append("STATE (your last hop's belief — verify, then replace):")
            for line in chain.state.splitlines():
                lines.append(f"  {line}")
        else:
            lines.append("STATE: none yet — this is the first hop.")
        return "\n".join(lines)

    # ── internals ────────────────────────────────────────────────────────

    def _schedule_hop(self, chain_id: int, at: datetime, instruction: str,
                      source_session_id: Optional[int]) -> int:
        hop_n = self._bump_hop_count(chain_id)
        summary = instruction.splitlines()[0][:80]
        hop_id = get_intention_manager().create_intention(
            content=f"Chain {chain_id} hop {hop_n}: {summary}",
            trigger_type="time",
            trigger_at=at,
            context=None,
            source_session_id=source_session_id,
            chain_id=chain_id,
        )
        if not hop_id:
            raise ChainError(f"Could not schedule hop {hop_n} of chain {chain_id}.")
        return hop_id

    @db_retry()
    def _bump_hop_count(self, chain_id: int) -> int:
        with self._lock_manager.acquire("database"):
            with get_database().get_connection() as conn:
                conn.execute("UPDATE chains SET hop_count = hop_count + 1 WHERE id = ?", (chain_id,))
                row = conn.execute("SELECT hop_count FROM chains WHERE id = ?", (chain_id,)).fetchone()
        return int(row["hop_count"])

    @db_retry()
    def _store_state(self, chain_id: int, state: str) -> None:
        with self._lock_manager.acquire("database"):
            get_database().execute("UPDATE chains SET state = ? WHERE id = ?", (state, chain_id))

    @staticmethod
    def _parse_future_time(expr: str, now: datetime, what: str) -> datetime:
        if not (expr or "").strip():
            raise ChainError(f"{what} is required.")
        try:
            return resolve_when(expr, now)
        except WhenError as e:
            raise ChainError(f"{what}: {e}") from None

    @staticmethod
    def _row_to_chain(row) -> Chain:
        return Chain(
            id=row["id"],
            instruction=row["instruction"],
            state=row["state"] or "",
            expires_at=_parse_dt(row["expires_at"]),
            status=row["status"],
            hop_count=int(row["hop_count"] or 0),
            outcome=row["outcome"],
            created_at=_parse_dt(row["created_at"]),
            closed_at=_parse_dt(row["closed_at"]),
            source_session_id=row["source_session_id"],
        )


_chain_manager: Optional[ChainManager] = None


def get_chain_manager() -> ChainManager:
    global _chain_manager
    if _chain_manager is None:
        _chain_manager = ChainManager()
    return _chain_manager


def chain_ids_of(intentions) -> List[int]:
    """Distinct chain ids among a batch of intentions, in order."""
    seen: List[int] = []
    for i in intentions:
        cid = getattr(i, "chain_id", None)
        if cid is not None and cid not in seen:
            seen.append(cid)
    return seen


def chain_tag(intentions) -> Optional[str]:
    """The from_user tag for a hop's turns, 'chain:<id>' — or None when the
    batch holds no hop. Several chains due on one tick share one pulse and
    one tag ('chain:7,9'); the journal query for either uses LIKE."""
    ids = chain_ids_of(intentions)
    if not ids:
        return None
    return "chain:" + ",".join(str(i) for i in ids)
