"""
Track A, Phase 5 — Whisper parsing (core/whisper.py) and visibility
scoping (memory/conversation.py + send_private handler).

Invariants pinned here:
- parse_private_prefix table: case-insensitive, standalone-token,
  bare '/private', leading-whitespace handling.
- I1: a turn with visibility=X is never returned by
  get_recent_for_display(Y) for any Y != X (including Y=None and
  Y='unknown').
- I5: get_api_messages is UNFILTERED by design — the model sees every
  turn, tagged "<private from X>" / "<private to X>".
- send_private handler blocks nonexistent and 'unknown' recipients and
  persists visibility=<recipient> on success.
- Case hazard (documented, not xfailed): SQLite '=' is case-sensitive on
  TEXT, so get_recent_for_display("Alex") does NOT match turns stored
  with visibility='alex'. core/users.py lowercases on lookup, but the
  websocket interface passes ws.state.username raw — the lowercasing fix
  belongs at the web_server boundary, so this suite asserts current
  storage-layer behavior.
"""

from tests.conftest import evict_core_stubs

evict_core_stubs()

import pytest  # noqa: E402

from core.whisper import parse_private_prefix  # noqa: E402


# ---------------------------------------------------------------------------
# parse_private_prefix table
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        # Plain prefix
        ("/private hello there", ("hello there", True)),
        # Case-insensitive
        ("/PRIVATE hello", ("hello", True)),
        ("/PrIvAtE hello", ("hello", True)),
        # Standalone-token: tab / newline / CR separators all count
        ("/private\thello", ("hello", True)),
        ("/private\nhello", ("hello", True)),
        ("/private\rhello", ("hello", True)),
        # Bare '/private' → empty private message
        ("/private", ("", True)),
        ("/private   ", ("", True)),
        # Leading whitespace stripped before matching
        ("   /private hi", ("hi", True)),
        ("\t/private hi", ("hi", True)),
        # Trailing whitespace of the body is preserved verbatim
        ("/private hi  ", ("hi  ", True)),
        # NOT standalone → not private, text unchanged
        ("/privateer message", ("/privateer message", False)),
        ("/private, hi", ("/private, hi", False)),
        ("/privatehello", ("/privatehello", False)),
        # Prefix not at the start → not private
        ("hello /private", ("hello /private", False)),
        # Non-private text returned verbatim (leading whitespace kept)
        ("  hello", ("  hello", False)),
        ("hello", ("hello", False)),
        # Empty input
        ("", ("", False)),
    ],
)
def test_parse_private_prefix_table(raw, expected):
    assert parse_private_prefix(raw) == expected


# ---------------------------------------------------------------------------
# Visibility fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def conv_mgr(fresh_db, monkeypatch):
    """A ConversationManager bound to the fresh temp DB, with the
    extraction trigger stubbed out and process-level caches reset."""
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod
    import memory.extractor as extractor_mod

    # Fresh temporal tracker → sessions come from the temp DB.
    monkeypatch.setattr(temporal_mod, "_tracker", None)
    # Display-name cache is module-global; clear so 'alex'→'Alex'
    # resolves against THIS db and doesn't leak between tests.
    conv_mod._DISPLAY_NAME_CACHE.clear()

    class _NoExtract:
        def check_and_extract(self):
            return 0

    monkeypatch.setattr(
        extractor_mod, "get_memory_extractor", lambda: _NoExtract()
    )
    return conv_mod.init_conversation_manager()


def _seed_turns(mgr):
    """Public + per-user private turns. Returns ids by label.

    created_at is rewritten to distinct, increasing timestamps: the
    conversations table stamps CURRENT_TIMESTAMP at second granularity.
    The turn-order queries now carry an id tiebreak (created_at, id), so
    this spacing is belt-and-suspenders for visibility assertions, not a
    correctness requirement."""
    from core.database import get_database

    ids = {}
    ids["pub_user"] = mgr.add_turn(
        "user", "public hello from alex", from_user="alex")
    ids["pub_asst"] = mgr.add_turn("assistant", "public reply")
    ids["alex_whisper"] = mgr.add_turn(
        "user", "alex secret", from_user="alex", visibility="alex")
    ids["to_jordan"] = mgr.add_turn(
        "assistant", "jordan-only reply", visibility="jordan")

    db = get_database()
    for offset, turn_id in enumerate(
        [ids["pub_user"], ids["pub_asst"], ids["alex_whisper"], ids["to_jordan"]]
    ):
        db.execute(
            "UPDATE conversations SET created_at = ? WHERE id = ?",
            (f"2026-07-29 10:00:{offset:02d}", turn_id),
        )
    return ids


# ---------------------------------------------------------------------------
# I1: display reads never leak another user's private turns
# ---------------------------------------------------------------------------

def test_display_filter_matrix(conv_mgr):
    _seed_turns(conv_mgr)

    def contents(viewer):
        return [
            t.content
            for t in conv_mgr.get_recent_for_display(viewer, limit=50)
        ]

    alex_view = contents("alex")
    assert "alex secret" in alex_view
    assert "jordan-only reply" not in alex_view
    assert "public hello from alex" in alex_view
    assert "public reply" in alex_view

    jordan_view = contents("jordan")
    assert "jordan-only reply" in jordan_view
    assert "alex secret" not in jordan_view
    assert "public hello from alex" in jordan_view

    # Viewer None (no login) sees public only.
    none_view = contents(None)
    assert "alex secret" not in none_view
    assert "jordan-only reply" not in none_view
    assert "public hello from alex" in none_view

    # The 'unknown' fallback viewer sees public only.
    unknown_view = contents("unknown")
    assert "alex secret" not in unknown_view
    assert "jordan-only reply" not in unknown_view
    assert "public reply" in unknown_view


def test_display_filter_case_hazard_documented(conv_mgr):
    """SQLite '=' on TEXT is case-sensitive: a viewer string 'Alex' does
    NOT match turns stored with visibility='alex'. This is current
    behavior, asserted deliberately: the interface layer passes
    ws.state.username raw, so a mixed-case login would silently hide the
    user's own whispers. Intended fix is lowercasing at the web_server
    boundary (core/users.py already lowercases on lookup) — not in this
    storage-layer query."""
    conv_mgr.add_turn(
        "user", "alex secret", from_user="alex", visibility="alex")

    lower_view = [
        t.content for t in conv_mgr.get_recent_for_display("alex", limit=50)
    ]
    assert "alex secret" in lower_view

    mixed_view = [
        t.content for t in conv_mgr.get_recent_for_display("Alex", limit=50)
    ]
    assert "alex secret" not in mixed_view  # documented hazard


# ---------------------------------------------------------------------------
# I5: the model-facing transcript is unfiltered but tagged
# ---------------------------------------------------------------------------

def test_api_messages_unfiltered_with_private_tags(conv_mgr):
    _seed_turns(conv_mgr)

    messages = conv_mgr.get_api_messages()
    flat = "\n".join(m["content"] for m in messages)

    # The model sees ALL turns — including both users' private ones...
    assert "alex secret" in flat
    assert "jordan-only reply" in flat
    assert "public hello from alex" in flat

    # ...tagged with display names so it knows the scoping.
    assert "<private from Alex>" in flat
    assert "<private to Jordan>" in flat
    # Public turns carry no private tag.
    public_lines = [
        line for line in flat.splitlines() if "public hello" in line
    ]
    assert public_lines and all("<private" not in l for l in public_lines)


# ---------------------------------------------------------------------------
# send_private handler guards
# ---------------------------------------------------------------------------

@pytest.fixture
def private_handler():
    from agency.commands.handlers.send_private_handler import (
        SendPrivateHandler,
    )
    return SendPrivateHandler()


def test_send_private_missing_arguments(conv_mgr, private_handler):
    result = private_handler.execute("", {"private_input": {}})
    assert result.error is not None
    assert "requires both" in result.error.message

    result = private_handler.execute(
        "", {"private_input": {"to_user": "jordan", "content": "   "}})
    assert result.error is not None


def test_send_private_blocks_nonexistent_user(conv_mgr, private_handler):
    result = private_handler.execute(
        "", {"private_input": {"to_user": "ghost", "content": "boo"}})
    assert result.error is not None
    assert "No user named 'ghost'" in result.error.message
    assert result.data is None


def test_send_private_blocks_unknown_user(conv_mgr, private_handler):
    result = private_handler.execute(
        "", {"private_input": {"to_user": "unknown", "content": "hi"}})
    assert result.error is not None
    assert "system fallback" in result.error.message
    assert result.data is None


def test_send_private_persists_scoped_turn_and_dispatches(
    conv_mgr, private_handler
):
    delivered = []
    result = private_handler.execute(
        "",
        {
            # Mixed case in, lowercased username out.
            "private_input": {"to_user": "Jordan", "content": "just for you"},
            "private_message_callback": delivered.append,
        },
    )

    assert result.error is None
    assert result.data["to_user"] == "jordan"
    turn_id = result.data["turn_id"]
    assert turn_id is not None

    turn = conv_mgr.get_turn(turn_id)
    assert turn.role == "assistant"
    assert turn.visibility == "jordan"
    assert turn.content == "just for you"

    assert delivered == [{"to_user": "jordan", "text": "just for you"}]

    # And the scoped turn obeys I1 on read-back.
    alex_view = [
        t.content for t in conv_mgr.get_recent_for_display("alex", limit=50)
    ]
    assert "just for you" not in alex_view


def test_send_private_callback_failure_keeps_turn(conv_mgr, private_handler):
    def bad_callback(payload):
        raise RuntimeError("socket gone")

    result = private_handler.execute(
        "",
        {
            "private_input": {"to_user": "jordan", "content": "still stored"},
            "private_message_callback": bad_callback,
        },
    )
    assert result.error is None
    turn = conv_mgr.get_turn(result.data["turn_id"])
    assert turn is not None and turn.visibility == "jordan"
