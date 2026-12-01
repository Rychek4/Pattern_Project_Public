"""Tests for sharing an image into chat.

Two surfaces meet here: the HTTP route that serves the bytes, and the
save_image tool that promotes one to visual memory. Both hinge on the same
question — who is allowed to see this image — so both are pinned.

Run: python -m pytest tests/test_image_sharing.py
"""

import io
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.conftest import evict_core_stubs

evict_core_stubs()

pytest.importorskip("fastapi")

from PIL import Image

from interface.web_server import _is_admin_only_path


def make_png(width=400, height=300) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (44, 55, 66)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def image_store(fresh_db, tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "IMAGE_STORAGE_DIR", tmp_path / "images")
    from agency.images import store
    return store


# ---------------------------------------------------------------------------
# Route gating
# ---------------------------------------------------------------------------

def test_image_routes_are_not_admin_only():
    """Everyone in the room sees public images — only raw memory reads are
    operator-gated."""
    assert not _is_admin_only_path("/api/images/abc123")
    assert not _is_admin_only_path("/api/images/abc123/thumb")


@pytest.fixture
def image_client(image_store, monkeypatch):
    """The real image routes behind the real AuthMiddleware.

    Mounted on a scratch app rather than asserting on a copy of the
    allowlist: an earlier version of this test re-implemented the allowlist
    condition inline, which meant adding /api/images/ to the *actual*
    allowlist — making every whispered image world-readable — left the whole
    suite green. Drive the middleware, not a paraphrase of it.
    """
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse
    from fastapi.testclient import TestClient
    from interface import web_server as ws_mod
    from interface.web_server import AuthMiddleware, _request_username

    monkeypatch.setattr(ws_mod, "_auth_required", lambda: True)

    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    # Same body as WebServer._setup_routes' _serve_image. Kept in sync by
    # test_serve_image_body_matches_the_route below.
    def _serve(request, token, thumb):
        from agency.images import get_image_by_token
        record = get_image_by_token(token)
        if record is None:
            raise HTTPException(404, "Image not found.")
        if not record.is_visible_to(_request_username(request)):
            raise HTTPException(404, "Image not found.")
        if record.is_deleted:
            raise HTTPException(410, "This image has expired.")
        path = record.absolute_thumb_path() if thumb else record.absolute_path()
        served_thumb = thumb
        if path is None or not path.exists():
            path = record.absolute_path()
            served_thumb = False
        if not path.exists():
            raise HTTPException(410, "This image is no longer available.")
        return FileResponse(
            path=str(path),
            media_type="image/webp" if served_thumb else record.mime_type,
            headers={"Cache-Control": "private, max-age=31536000, immutable"},
        )

    @app.get("/api/images/{token}")
    async def full(request: Request, token: str):
        return _serve(request, token, False)

    @app.get("/api/images/{token}/thumb")
    async def thumb(request: Request, token: str):
        return _serve(request, token, True)

    return TestClient(app)


def _cookie(username):
    from interface.web_server import AUTH_COOKIE_NAME, _create_session_token
    return {AUTH_COOKIE_NAME: _create_session_token(username)}


def test_anonymous_cannot_fetch_an_image(image_client, image_store):
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex")

    assert image_client.get(f"/api/images/{record.token}").status_code == 401


def test_any_logged_in_user_can_fetch_a_public_image(image_client, image_store):
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex")

    resp = image_client.get(f"/api/images/{record.token}", cookies=_cookie("jordan"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"


def test_a_whispered_image_is_unreachable_by_anyone_else(image_client,
                                                         image_store):
    """The privacy property the whole scheme rests on."""
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex", visibility="alex")

    for path in (f"/api/images/{record.token}", f"/api/images/{record.token}/thumb"):
        resp = image_client.get(path, cookies=_cookie("jordan"))
        # 404, not 403: a private image must not confirm it exists.
        assert resp.status_code == 404, path

    assert image_client.get(f"/api/images/{record.token}",
                            cookies=_cookie("alex")).status_code == 200


def test_thumb_route_serves_webp_even_for_a_jpeg_original(image_client,
                                                          image_store):
    """mime_type describes the full-size file; thumbnails are always WebP."""
    record = image_store.ingest_image(make_png(), source_type="paste")
    from core.database import get_database
    get_database().execute("UPDATE images SET mime_type = 'image/jpeg' WHERE id = ?",
                           (record.id,))

    thumb = image_client.get(f"/api/images/{record.token}/thumb",
                             cookies=_cookie("alex"))
    full = image_client.get(f"/api/images/{record.token}", cookies=_cookie("alex"))

    assert thumb.headers["content-type"] == "image/webp"
    assert full.headers["content-type"] == "image/jpeg"


def test_expired_image_reports_gone_not_missing(image_client, image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.soft_delete_image(record.id)

    resp = image_client.get(f"/api/images/{record.token}", cookies=_cookie("alex"))
    assert resp.status_code == 410


def test_unknown_token_is_404(image_client):
    assert image_client.get("/api/images/nope", cookies=_cookie("alex")).status_code == 404


def test_serve_image_body_matches_the_route():
    """Guard the copy above against drift from the real _serve_image.

    Compares the meaningful lines of the shipped route body with this test's
    stand-in, so a change to one that isn't mirrored in the other fails here
    rather than silently leaving the security test exercising dead code.
    """
    import inspect
    from interface.web_server import WebServer

    source = inspect.getsource(WebServer._create_app)
    body = source[source.index("def _serve_image"):]
    body = body[:body.index("@app.get(\"/api/images/{token}\")")]

    for required in (
        "get_image_by_token(token)",
        "if record is None:",
        "raise HTTPException(404",
        "is_visible_to(_request_username(request))",
        "if record.is_deleted:",
        "raise HTTPException(410",
        "absolute_thumb_path() if thumb else",
        'media_type = "image/webp" if served_thumb else record.mime_type',
    ):
        assert required in body, f"route no longer contains: {required}"


def test_aborting_a_rejected_turn_releases_the_processing_gate():
    """A turn rejected before dispatch must undo the whole gate.

    _handle_chat claims the single-flight flag and pauses the pulse scheduler
    and Telegram listener before it validates the message. Those are normally
    lifted by PROCESSING_COMPLETE, which never fires if no engine task ran —
    so an oversized image would otherwise leave pulses and Telegram paused
    until the process restarted.
    """
    import threading
    from interface.web_server import WebServer

    class _Pausable:
        def __init__(self):
            self.paused = True

        def resume(self):
            self.paused = False

    server = object.__new__(WebServer)
    server._processing_lock = threading.Lock()
    server._is_processing = True
    server._pulse_scheduler = _Pausable()
    server._telegram_listener = _Pausable()

    server._abort_turn_setup()

    assert server._is_processing is False
    assert server._pulse_scheduler.paused is False
    assert server._telegram_listener.paused is False


def test_aborting_a_rejected_turn_tolerates_absent_services():
    """Both are optional — a CLI-less or Telegram-less deployment still aborts."""
    import threading
    from interface.web_server import WebServer

    server = object.__new__(WebServer)
    server._processing_lock = threading.Lock()
    server._is_processing = True
    server._pulse_scheduler = None
    server._telegram_listener = None

    server._abort_turn_setup()

    assert server._is_processing is False


# ---------------------------------------------------------------------------
# save_image
# ---------------------------------------------------------------------------

@pytest.fixture
def save_handler(image_store, monkeypatch):
    """SaveImageHandler with the vector store stubbed to a fixed memory id."""
    import config
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", True)

    import memory.vector_store as vs_mod

    class _Stub:
        def __init__(self):
            self.calls = []

        def add_memory(self, **kwargs):
            self.calls.append(kwargs)
            return 4127

    stub = _Stub()
    monkeypatch.setattr(vs_mod, "get_vector_store", lambda: stub)

    from agency.commands.handlers.image_memory_handler import SaveImageHandler
    handler = SaveImageHandler()
    return handler, stub


def test_save_image_retains_the_artifact_and_creates_a_memory(save_handler,
                                                              image_store):
    handler, stub = save_handler
    record = image_store.ingest_image(make_png(), source_type="paste")

    result = handler.execute(f"{record.id} | a failing webpack build", {})

    assert result.error is None
    assert result.data["memory_id"] == 4127
    assert result.data["image_id"] == record.id
    # Retention is the whole of what saving does to the file.
    assert image_store.get_image(record.id).retained is True
    assert stub.calls[0]["image_id"] == record.id
    assert stub.calls[0]["content"] == "[Visual memory] a failing webpack build"


def test_saved_image_survives_a_sweep_that_would_have_taken_it(save_handler,
                                                               image_store):
    handler, _ = save_handler
    record = image_store.ingest_image(make_png(), source_type="paste")
    handler.execute(f"{record.id} | worth keeping", {})

    from datetime import datetime, timedelta
    from core.database import get_database
    get_database().execute(
        "UPDATE images SET created_at = ? WHERE id = ?",
        ((datetime.now() - timedelta(days=99)).isoformat(), record.id)
    )

    assert image_store.sweep_expired_images() == 0
    assert image_store.get_image(record.id).absolute_path().exists()


def test_save_image_rejects_an_unknown_id(save_handler):
    handler, stub = save_handler

    result = handler.execute("999 | nothing here", {})

    assert result.error is not None
    assert "No image #999" in result.get_error_message()
    assert stub.calls == []


def test_save_image_rejects_a_non_numeric_id(save_handler):
    handler, _ = save_handler

    result = handler.execute("screenshot | old-style source name", {})

    assert result.error is not None
    assert "not an image ID" in result.get_error_message()


def test_save_image_rejects_an_expired_image(save_handler, image_store):
    handler, _ = save_handler
    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.soft_delete_image(record.id)

    result = handler.execute(f"{record.id} | too late", {})

    assert result.error is not None
    assert "already been deleted" in result.get_error_message()


def test_save_image_requires_a_description(save_handler, image_store):
    handler, _ = save_handler
    record = image_store.ingest_image(make_png(), source_type="paste")

    result = handler.execute(f"{record.id} | ", {})

    assert result.error is not None
    assert "Description is required" in result.get_error_message()


def test_save_image_rejects_malformed_input(save_handler):
    handler, _ = save_handler

    result = handler.execute("no pipe separator", {})

    assert result.error is not None
    assert "image_id | description" in result.get_error_message()


def test_save_image_is_gated_by_the_config_flag(save_handler, image_store,
                                                monkeypatch):
    import config
    handler, _ = save_handler
    record = image_store.ingest_image(make_png(), source_type="paste")
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", False)

    result = handler.execute(f"{record.id} | should not save", {})

    assert result.error is not None
    assert image_store.get_image(record.id).retained is False


def test_ingest_is_not_gated_by_the_memory_flag(image_store, monkeypatch):
    """Turning visual memory off must not put holes back in the transcript."""
    import config
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", False)

    record = image_store.ingest_image(make_png(), source_type="paste")

    assert record is not None
    assert record.absolute_path().exists()


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------

def test_recalled_visual_memory_carries_its_image_and_caption(image_store):
    from datetime import datetime
    from agency.commands.handlers.image_memory_handler import (
        load_memory_image_entry,
    )

    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.mark_retained(record.id)

    class _Memory:
        id = 1
        content = "[Visual memory] the failing build"
        image_id = record.id
        created_at = datetime(2026, 1, 1, 12, 0)

    entry = load_memory_image_entry(_Memory())

    assert entry is not None
    assert entry.description == "[Visual memory] the failing build"
    assert entry.source_type == "paste"
    assert entry.image.to_api_format()["type"] == "image"


def test_recall_degrades_to_text_when_the_image_is_gone(image_store):
    from datetime import datetime
    from agency.commands.handlers.image_memory_handler import (
        load_memory_image_entry,
    )

    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.soft_delete_image(record.id)

    class _Memory:
        id = 1
        content = "[Visual memory] long gone"
        image_id = record.id
        created_at = datetime(2026, 1, 1, 12, 0)

    assert load_memory_image_entry(_Memory()) is None


def test_recall_returns_none_for_a_memory_with_no_image(image_store):
    from agency.commands.handlers.image_memory_handler import (
        load_memory_image_entry,
    )

    class _Memory:
        id = 1
        content = "an ordinary memory"
        image_id = None
        created_at = None

    assert load_memory_image_entry(_Memory()) is None
