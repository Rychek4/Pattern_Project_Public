"""
Track A, Phase 2 — ConversationManager tests
.

Covers: get_api_messages formatting (privacy tags, speaker prefix, same-role
merge, leading-non-user drop, 50-turn safety cap, first-is-user), the
extraction/context partition (get_unprocessed_turns ASC vs get_context_window
DESC+reverse over the same set), get_unprocessed_count accuracy,
mark_processed idempotence, the empty-assistant-content contract,
_resolve_display_name fallback + cache staleness, the visibility filter in
get_recent_for_display, and the BUG-12 fail-open pin on _row_to_turn.

No LLM, no network: add_turn's extraction hook is patched to a no-op.
"""

from tests.conftest import evict_core_stubs, vec_at  # noqa: F401

evict_core_stubs()

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import config  # noqa: E402
from memory.conversation import (  # noqa: E402
    ConversationManager,
    _resolve_display_name,
)

# Recent base time so fuzzy relative timestamps are well-formed. Expressed as
# naive UTC to mirror what SQLite CURRENT_TIMESTAMP actually stores —
# _row_to_turn converts to local at read time.
BASE = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)


def insert_turn(db, i, role="user", content=None, from_user=None,
                visibility=None, processed=False, session_id=1):
    """Insert one turn with a deterministic, strictly increasing created_at.

    Direct SQL (not add_turn) so tests control created_at explicitly. The
    schema default CURRENT_TIMESTAMP has second granularity; the turn-order
    queries now carry an id tiebreak (created_at, id — see
    test_same_second_turns_order_by_id), so spaced timestamps here are a
    convenience, not a correctness requirement.
    """
    if content is None:
        content = f"c{i:03d}"
    db.execute(
        "INSERT INTO conversations "
        "(session_id, role, content, input_type, created_at, from_user, "
        " visibility, processed_for_memory) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, role, content, "text",
         (BASE + timedelta(seconds=i)).isoformat(),
         from_user, visibility, processed),
    )


@pytest.fixture
def conv(fresh_db, monkeypatch):
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod

    monkeypatch.setattr(temporal_mod, "_tracker", None)
    monkeypatch.setattr(conv_mod, "_conversation_manager", None)
    monkeypatch.setattr(conv_mod, "_DISPLAY_NAME_CACHE", {})

    # add_turn triggers extraction via memory.extractor.get_memory_extractor
    # (imported inside the function) — patch it so no daemon thread ever runs.
    class _NoopExtractor:
        def check_and_extract(self):
            pass

    monkeypatch.setattr(
        "memory.extractor.get_memory_extractor", lambda: _NoopExtractor()
    )

    cm = ConversationManager()
    return SimpleNamespace(db=fresh_db, cm=cm)


# ---------------------------------------------------------------------------
# get_api_messages
# ---------------------------------------------------------------------------

def test_api_messages_privacy_tags_and_speaker_prefix(conv):
    insert_turn(conv.db, 0, "user", "hello there", from_user="alex")
    insert_turn(conv.db, 1, "assistant", "hi Alex")
    insert_turn(conv.db, 2, "user", "a secret thing", from_user="alex",
                visibility="alex")
    insert_turn(conv.db, 3, "assistant", "your secret is safe",
                visibility="jordan")

    msgs = conv.cm.get_api_messages()
    assert len(msgs) == 4

    # Public user turn: "(fuzzy time) Alex: content" — prefix, no tag.
    assert msgs[0]["role"] == "user"
    assert re.match(r"^\(.+\) Alex: hello there$", msgs[0]["content"])
    # Public assistant turn: no speaker prefix, no tag.
    assert re.match(r"^\(.+\) hi Alex$", msgs[1]["content"])
    # Whisper from a user: tag precedes the speaker prefix.
    assert "<private from Alex> Alex: a secret thing" in msgs[2]["content"]
    # Private assistant reply: recipient tag.
    assert "<private to Jordan> your secret is safe" in msgs[3]["content"]


def test_api_messages_merges_consecutive_same_role(conv):
    insert_turn(conv.db, 0, "user", "question one", from_user="alex")
    insert_turn(conv.db, 1, "assistant", "first answer part")
    insert_turn(conv.db, 2, "assistant", "second answer part")

    msgs = conv.cm.get_api_messages()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert "first answer part" in msgs[1]["content"]
    assert "\n\n" in msgs[1]["content"]
    assert "second answer part" in msgs[1]["content"]


def test_api_messages_drops_leading_non_user_and_skips_system_empty(conv):
    insert_turn(conv.db, 0, "assistant", "orphan assistant opening")
    insert_turn(conv.db, 1, "system", "pulse fired", from_user="pulse:reflective")
    insert_turn(conv.db, 2, "user", "real opening", from_user="alex")
    insert_turn(conv.db, 3, "user", "   ", from_user="alex")  # whitespace-only
    insert_turn(conv.db, 4, "assistant", "reply")

    msgs = conv.cm.get_api_messages()
    # System + empty turns filtered; leading assistant popped; first is user.
    assert msgs[0]["role"] == "user"
    assert "real opening" in msgs[0]["content"]
    assert all("orphan assistant opening" not in m["content"] for m in msgs)
    assert all("pulse fired" not in m["content"] for m in msgs)
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_api_messages_safety_cap_at_50(conv):
    # 60 unprocessed turns; cap = CONTEXT_OVERFLOW_TRIGGER (40) +
    # CONTEXT_EXTRACTION_BATCH (10) = 50 → only the newest 50 survive.
    for i in range(60):
        role = "user" if i % 2 == 0 else "assistant"
        insert_turn(conv.db, i, role,
                    from_user="alex" if role == "user" else None)

    msgs = conv.cm.get_api_messages()
    joined = " | ".join(m["content"] for m in msgs)
    assert "c009" not in joined   # oldest 10 fell off the cap
    assert "c010" in joined       # newest 50 start here (c010 is a user turn)
    assert msgs[0]["role"] == "user"
    # Strict alternation preserved → nothing merged → exactly 50 messages.
    assert len(msgs) == 50
    for a, b in zip(msgs, msgs[1:]):
        assert a["role"] != b["role"]


# ---------------------------------------------------------------------------
# Extraction/context partition
# ---------------------------------------------------------------------------

def test_unprocessed_and_context_window_partition_same_set(conv):
    for i in range(45):
        insert_turn(conv.db, i, "user" if i % 2 == 0 else "assistant")

    oldest = conv.cm.get_unprocessed_turns(limit=15)     # extraction end (ASC)
    newest = conv.cm.get_context_window(limit=30)        # context end (DESC+rev)

    oldest_ids = [t.id for t in oldest]
    newest_ids = [t.id for t in newest]

    # Opposite ends of the same set: disjoint, and together the whole set.
    assert set(oldest_ids) & set(newest_ids) == set()
    assert set(oldest_ids) | set(newest_ids) == set(range(1, 46))
    # Both come back in chronological (ascending) order.
    assert oldest_ids == sorted(oldest_ids) == list(range(1, 16))
    assert newest_ids == sorted(newest_ids) == list(range(16, 46))


def test_context_window_and_unprocessed_exclude_processed(conv):
    for i in range(6):
        insert_turn(conv.db, i, "user", processed=(i < 2))
    assert [t.id for t in conv.cm.get_unprocessed_turns(limit=100)] == [3, 4, 5, 6]
    assert [t.id for t in conv.cm.get_context_window(limit=100)] == [3, 4, 5, 6]


def test_same_second_turns_order_by_id(conv):
    """PIN: identical created_at values (CURRENT_TIMESTAMP has second
    granularity, so same-second inserts are routine) are broken by insertion
    id — ordering stays deterministic and chronological in every turn-order
    query."""
    same_moment = BASE.isoformat()
    for i in range(6):
        conv.db.execute(
            "INSERT INTO conversations "
            "(session_id, role, content, input_type, created_at, "
            " processed_for_memory) VALUES (?, ?, ?, ?, ?, ?)",
            (1, "user" if i % 2 == 0 else "assistant", f"tied {i}", "text",
             same_moment, False),
        )

    assert [t.id for t in conv.cm.get_unprocessed_turns(limit=100)] == [1, 2, 3, 4, 5, 6]
    assert [t.id for t in conv.cm.get_context_window(limit=100)] == [1, 2, 3, 4, 5, 6]
    # The DESC + limit path must keep the NEWEST (highest-id) tied turns.
    assert [t.id for t in conv.cm.get_context_window(limit=3)] == [4, 5, 6]
    assert [t.id for t in conv.cm.get_session_history(session_id=1, limit=3)] == [4, 5, 6]


# ---------------------------------------------------------------------------
# get_unprocessed_count / mark_processed
# ---------------------------------------------------------------------------

def test_get_unprocessed_count_accuracy(conv):
    for i in range(8):
        insert_turn(conv.db, i, "user", processed=(i % 4 == 0))  # 2 processed
    assert conv.cm.get_unprocessed_count() == 6

    conv.cm.mark_processed([2, 3])
    assert conv.cm.get_unprocessed_count() == 4


def test_mark_processed_idempotent(conv):
    for i in range(4):
        insert_turn(conv.db, i, "user")

    conv.cm.mark_processed([1, 2])
    assert conv.cm.get_unprocessed_count() == 2
    # Re-marking the same ids (and an already-processed superset) is harmless.
    conv.cm.mark_processed([1, 2])
    assert conv.cm.get_unprocessed_count() == 2
    conv.cm.mark_processed([])  # no-op, no error
    assert conv.cm.get_unprocessed_count() == 2
    rows = conv.db.execute(
        "SELECT processed_for_memory FROM conversations ORDER BY id", fetch=True
    )
    assert [bool(r["processed_for_memory"]) for r in rows] == [True, True, False, False]


# ---------------------------------------------------------------------------
# add_turn: empty assistant content
# ---------------------------------------------------------------------------

def test_empty_assistant_content_not_stored_returns_none(conv):
    assert conv.cm.add_turn("assistant", "") is None
    assert conv.cm.add_turn("assistant", "   \n  ") is None
    assert conv.cm.add_turn("assistant", None) is None
    rows = conv.db.execute("SELECT * FROM conversations", fetch=True)
    assert rows == []
    # Caller contract (chat_engine.py:800): the None is discarded by the
    # caller — a tool-only assistant response simply never enters history.

    # Non-empty assistant content stores normally and returns the id.
    turn_id = conv.cm.add_turn("assistant", "actual words")
    assert isinstance(turn_id, int)
    # The empty-content guard is assistant-only: user turns are not screened.
    assert isinstance(conv.cm.add_turn("user", "", from_user="alex"), int)


# ---------------------------------------------------------------------------
# _resolve_display_name
# ---------------------------------------------------------------------------

def test_resolve_display_name_lookup_fallback_and_passthrough(conv):
    assert _resolve_display_name("alex") == "Alex"       # users table
    assert _resolve_display_name("cass") == "Cass"         # no row → capitalize
    assert _resolve_display_name("pulse:reflective") == "pulse:reflective"
    assert _resolve_display_name("") == ""


def test_resolve_display_name_cache_staleness(conv):
    """CURRENT behavior, documented per plan: the display-name cache is
    populated on first lookup and never invalidated — a renamed user keeps
    the old name for the process lifetime. Note the fallback for a user with
    NO row is cached too, so creating the user later doesn't take effect
    either."""
    assert _resolve_display_name("alex") == "Alex"
    conv.db.execute(
        "UPDATE users SET display_name = 'Alex Rivera' WHERE username = 'alex'"
    )
    assert _resolve_display_name("alex") == "Alex"  # stale, from cache

    assert _resolve_display_name("cass") == "Cass"    # fallback... and cached
    conv.db.execute(
        "INSERT INTO users (username, display_name) VALUES ('cass', 'Cassandra')"
    )
    assert _resolve_display_name("cass") == "Cass"    # still the stale fallback


# ---------------------------------------------------------------------------
# get_recent_for_display visibility filter
# ---------------------------------------------------------------------------

@pytest.fixture
def display_turns(conv):
    insert_turn(conv.db, 0, "user", "public from alex", from_user="alex")
    insert_turn(conv.db, 1, "user", "alex whisper", from_user="alex",
                visibility="alex")
    insert_turn(conv.db, 2, "user", "jordan whisper", from_user="jordan",
                visibility="jordan")
    insert_turn(conv.db, 3, "assistant", "private reply to jordan",
                visibility="jordan")
    insert_turn(conv.db, 4, "assistant", "public reply")
    insert_turn(conv.db, 5, "system", "pulse note", from_user="pulse:reflective")
    return conv


def test_display_viewer_sees_public_plus_own_private_only(display_turns):
    contents = [t.content for t in
                display_turns.cm.get_recent_for_display("alex", limit=20)]
    assert contents == ["public from alex", "alex whisper", "public reply"]

    contents = [t.content for t in
                display_turns.cm.get_recent_for_display("jordan", limit=20)]
    assert contents == ["public from alex", "jordan whisper",
                        "private reply to jordan", "public reply"]


def test_display_none_and_unknown_viewer_see_public_only(display_turns):
    for viewer in (None, "cass"):
        contents = [t.content for t in
                    display_turns.cm.get_recent_for_display(viewer, limit=20)]
        assert contents == ["public from alex", "public reply"]


def test_display_roles_filter_and_limit(display_turns):
    # Default roles exclude system turns even for a viewer who'd see them.
    contents = [t.content for t in
                display_turns.cm.get_recent_for_display("alex", limit=20)]
    assert "pulse note" not in contents
    # limit takes the MOST RECENT rows, returned oldest-first.
    contents = [t.content for t in
                display_turns.cm.get_recent_for_display("alex", limit=2)]
    assert contents == ["alex whisper", "public reply"]
    assert display_turns.cm.get_recent_for_display("alex", limit=0) == []


# ---------------------------------------------------------------------------
# BUG-12 pin: _row_to_turn fails open (conversation.py :673-684)
# ---------------------------------------------------------------------------
#
# Trigger realism, investigated: every production call site reaches
# _row_to_turn via Database.execute(..., fetch=True), which returns plain
# dicts built from `SELECT *` — on the current (v38) schema those rows always
# carry from_user/visibility/model keys, so the except never fires through
# the public API. The guard exists for rows predating the columns
# (pre-migration sqlite3.Row), i.e. a schema-drift / partial-SELECT anomaly.
# The pin below is therefore a direct unit test of the fail-open pattern, per
# plan instruction.

def _full_row(**overrides):
    row = {
        "id": 1,
        "session_id": 1,
        "role": "user",
        "content": "a whispered confidence",
        "input_type": "text",
        "created_at": BASE.isoformat(),
        "time_since_last_turn_seconds": None,
        "processed_for_memory": 0,
        "from_user": "alex",
        "visibility": "alex",
        "model": None,
    }
    row.update(overrides)
    return row


def test_row_to_turn_roundtrips_visibility_on_complete_row(conv):
    turn = conv.cm._row_to_turn(_full_row())
    assert turn.visibility == "alex"
    assert turn.from_user == "alex"
    assert turn.processed_for_memory is False


@pytest.mark.xfail(
    reason=(
        "BUG-12: _row_to_turn (conversation.py:673-684) wraps the "
        "visibility/from_user reads in `except (IndexError, KeyError)` and "
        "coerces to None — failing OPEN: a private turn whose visibility "
        "column cannot be read comes back as a public turn. Intended: fail "
        "closed (raise, or preserve a non-public scoping) so a read anomaly "
        "can never widen who sees a whisper."
    ),
    strict=True,
)
def test_row_to_turn_fails_closed_when_visibility_unreadable(conv):
    row = _full_row()
    del row["visibility"]  # read anomaly: the scoping column is missing
    try:
        turn = conv.cm._row_to_turn(row)
    except Exception:
        return  # raising is an acceptable fail-closed outcome
    # If it doesn't raise, the turn must NOT come back public.
    assert turn.visibility is not None
