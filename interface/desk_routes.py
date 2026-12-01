"""
Pattern Project - The Desk's HTTP routes

The human's edits to their Desk (docs/guides/DESK_USER_GUIDE.md) arrive here:
paste into the tray, set a thread's lines, file a scrap, add a link. Every
route is the web admin's only (the Desk is per user and only the
admin has one), gated twice: the path prefix is on AuthMiddleware's
admin-only list, and each handler checks again, like /api/admin/directive.

Every write answers with the fresh desk_state and pushes the same message
to every connection the owner has open, so a phone that pasted and a desk
that is watching show the same desk a moment later. The client renders
only from desk_state; the HTTP response is the same message, returned so
the caller need not wait on the socket.

A router factory rather than routes written inline in WebServer, so the
tests can mount the real routes behind the real middleware on a scratch
app instead of re-typing their bodies.
"""

import collections
import hmac
import re
import time
from typing import Any, Awaitable, Callable, Deque, Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from core.logger import log_error, log_info, log_warning

PushState = Callable[[str, Dict[str, Any]], Awaitable[None]]

# A tray paste that is exactly one URL becomes a quick link, typed by shape,
# rather than a scrap: a link is what it is, and a chip is how it is used.
_LONE_URL = re.compile(r"^\s*(https?://\S+)\s*$", re.I)

# The report route's bookkeeping, module-level like the briefing registry:
# accepted-report timestamps for the rate limit, and bad-token timestamps
# so a run of them is ledgered once rather than per request.
_accepted: Deque[float] = collections.deque()
_bad_tokens: Deque[float] = collections.deque()
_BAD_TOKEN_LEDGER_THRESHOLD = 10
_bad_token_ledgered_at: Optional[float] = None   # monotonic; None = never


def _reset_report_state() -> None:
    """For tests."""
    global _bad_token_ledgered_at
    _accepted.clear()
    _bad_tokens.clear()
    _bad_token_ledgered_at = None


def desk_message(owner: str) -> Dict[str, Any]:
    """The desk_state message for one owner, as the socket sends it."""
    from agency.desk import build_desk
    return {"type": "desk_state", **build_desk(owner)}


def desk_router(push_state: PushState) -> APIRouter:
    """Build the /api/desk routes. `push_state(owner, message)` delivers a
    desk_state to the owner's open connections after a write."""
    router = APIRouter(prefix="/api/desk")

    def _owner(request: Request) -> str:
        # Lazy import: web_server builds this router inside _create_app, so a
        # module-level import here would be circular.
        from interface.web_server import _is_admin, _request_username
        username = _request_username(request)
        if not _is_admin(username):
            raise HTTPException(403, "Admin access required")
        return username

    async def _body(request: Request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _int(value: Any, what: str, allow_none: bool = False) -> Optional[int]:
        if value is None and allow_none:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            raise HTTPException(400, f"'{what}' must be a number.")

    async def _answer(owner: str) -> JSONResponse:
        state = desk_message(owner)
        try:
            await push_state(owner, state)
        except Exception as e:
            # The write already happened; a failed push is a stale pane
            # until the next write, not a failed request.
            log_error(f"Desk: push after write failed: {e}")
        return JSONResponse(state)

    async def _write(request: Request, fn: Callable[[str, Dict[str, Any]], None]) -> JSONResponse:
        from agency.desk import DeskError
        owner = _owner(request)
        body = await _body(request)
        try:
            fn(owner, body)
        except DeskError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return await _answer(owner)

    # --- Read ---------------------------------------------------------------

    @router.get("")
    async def get_desk(request: Request):
        return JSONResponse(desk_message(_owner(request)))

    # --- Tray ---------------------------------------------------------------

    @router.post("/tray")
    async def post_tray(request: Request):
        from agency.desk import add_link, add_scrap

        def fn(owner, body):
            text = str(body.get("text") or "")
            m = _LONE_URL.match(text)
            if m:
                add_link(owner, m.group(1))
            else:
                add_scrap(owner, text, source="paste")
        return await _write(request, fn)

    # --- Files --------------------------------------------------------------
    #
    # A file dropped on the tray or on a card. The same whitelist and size cap
    # as the chat's upload and the AI's file tools (agency.desk.add_file), so
    # what lands is exactly what read_file can open. The scrap that records
    # it is the only thing that points at the file; serving it back goes
    # through the scrap id, behind the same admin gate as every desk route.

    @router.post("/files")
    async def post_file(request: Request, file: UploadFile = File(...),
                        thread_id: Optional[str] = Form(None)):
        from agency.desk import DeskError, add_file
        owner = _owner(request)
        tid = _int(thread_id, "thread_id", allow_none=True) if thread_id not in (None, "") else None
        data = await file.read()
        try:
            add_file(owner, file.filename or "upload", data, thread_id=tid, filed_by=owner)
        except DeskError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except OSError as e:
            log_error(f"Desk: file write failed: {e.__class__.__name__}")
            return JSONResponse({"error": "Failed to save the file."}, status_code=500)
        return await _answer(owner)

    @router.get("/files/{scrap_id}")
    async def get_file(request: Request, scrap_id: int):
        from agency.desk import file_path_for_scrap
        owner = _owner(request)
        path = file_path_for_scrap(owner, scrap_id)
        if path is None or not path.is_file():
            raise HTTPException(404, "File not found.")
        return FileResponse(path=str(path), filename=path.name,
                            media_type="application/octet-stream")

    # --- Reporters ----------------------------------------------------------
    #
    # Not the human's route: a machine's. No session cookie (the middleware
    # lets this one path through), a bearer token instead, compared in
    # constant time. Every refusal is a 404 with no detail, so the route
    # does not confirm its own existence to a stranger; it is simply off
    # when DESK_REPORT_TOKEN is unset. Caps and a rate limit bound what one
    # reporter can do; nothing in the body is executed or rendered as
    # markup. The report lands as a scrap (agency.desk.file_report), filed
    # under a thread when the repo or branch makes that plain, else in the
    # tray for the clerk.

    def _report_token() -> str:
        import config
        return str(getattr(config, "DESK_REPORT_TOKEN", "") or "").strip()

    def _rate_window() -> float:
        import config
        return float(getattr(config, "DESK_REPORT_RATE_WINDOW_SECONDS", 600))

    def _rate_limit() -> int:
        import config
        return int(getattr(config, "DESK_REPORT_RATE_LIMIT", 60))

    def _note_bad_token() -> None:
        global _bad_token_ledgered_at
        now = time.monotonic()
        _bad_tokens.append(now)
        while _bad_tokens and now - _bad_tokens[0] > _rate_window():
            _bad_tokens.popleft()
        if (len(_bad_tokens) >= _BAD_TOKEN_LEDGER_THRESHOLD
                and (_bad_token_ledgered_at is None
                     or now - _bad_token_ledgered_at > _rate_window())):
            _bad_token_ledgered_at = now
            from core.health_ledger import record_health_event
            record_health_event(
                "desk", "warning",
                f"{len(_bad_tokens)} report requests with a bad token in the last "
                f"{int(_rate_window())}s — someone is knocking on /api/desk/report."
            )

    def _over_rate() -> bool:
        now = time.monotonic()
        while _accepted and now - _accepted[0] > _rate_window():
            _accepted.popleft()
        return len(_accepted) >= _rate_limit()

    @router.post("/report")
    async def post_report(request: Request):
        from agency.desk import DeskError, desk_owner, file_report

        expected = _report_token()
        if not expected:
            raise HTTPException(404, "Not found.")
        auth = request.headers.get("authorization", "")
        given = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not given or not hmac.compare_digest(given, expected):
            _note_bad_token()
            raise HTTPException(404, "Not found.")
        if _over_rate():
            log_warning("Desk: report rate limit reached; refusing until the window moves on.")
            raise HTTPException(404, "Not found.")

        body = await _body(request)
        owner = desk_owner()
        try:
            landed = file_report(owner, body)
        except DeskError:
            raise HTTPException(404, "Not found.")
        _accepted.append(time.monotonic())
        where = f"thread {landed['thread_id']}" if landed["thread_id"] else "the tray"
        log_info(f"Desk: report from '{body.get('source') or 'claude code'}' landed in {where}",
                 prefix="🗂️")
        try:
            await push_state(owner, desk_message(owner))
        except Exception as e:
            log_error(f"Desk: push after report failed: {e}")
        return JSONResponse({"ok": True, **landed})

    # --- Threads ------------------------------------------------------------

    @router.post("/threads")
    async def post_thread(request: Request):
        from agency.desk import create_thread

        def fn(owner, body):
            create_thread(owner, body.get("name"), body.get("kind") or "other",
                          author=owner)
        return await _write(request, fn)

    # Registered before /threads/{thread_id}: Starlette takes the first
    # path match, and "{thread_id}" would otherwise claim "order".
    @router.put("/threads/order")
    async def put_thread_order(request: Request):
        from agency.desk import reorder_threads

        def fn(owner, body):
            ids = body.get("ids")
            if not isinstance(ids, list):
                raise HTTPException(400, "'ids' must be a list.")
            reorder_threads(owner, [_int(i, "ids") for i in ids])
        return await _write(request, fn)

    @router.put("/threads/{thread_id}")
    async def put_thread(request: Request, thread_id: int):
        from agency.desk import update_thread

        def fn(owner, body):
            update_thread(
                owner, thread_id, author=owner,
                name=body.get("name"), kind=body.get("kind"),
                state_text=body.get("state"), next_text=body.get("next"),
            )
        return await _write(request, fn)

    @router.post("/threads/{thread_id}/archive")
    async def post_thread_archive(request: Request, thread_id: int):
        from agency.desk import archive_thread

        def fn(owner, body):
            archive_thread(owner, thread_id, archived=bool(body.get("archived", True)), by=owner)
        return await _write(request, fn)

    @router.post("/threads/{thread_id}/archive_station")
    async def post_archive_station(request: Request, thread_id: int):
        """The sweep: put away every item at one station ("archive all 7 merged")."""
        from agency.desk import archive_station

        def fn(owner, body):
            archive_station(owner, thread_id, body.get("station"), by=owner)
        return await _write(request, fn)

    # --- Items on the flow (scraps, files, reports and links alike) --------

    @router.post("/items/{kind}/{item_id}/archive")
    async def post_item_archive(request: Request, kind: str, item_id: int):
        from agency.desk import archive_item

        def fn(owner, body):
            archive_item(owner, kind, item_id, archived=bool(body.get("archived", True)), by=owner)
        return await _write(request, fn)

    @router.put("/items/{kind}/{item_id}/station")
    async def put_item_station(request: Request, kind: str, item_id: int):
        from agency.desk import set_station

        def fn(owner, body):
            set_station(owner, kind, item_id, body.get("station") or None, by=owner)
        return await _write(request, fn)

    @router.put("/links/{link_id}/note")
    async def put_link_note(request: Request, link_id: int):
        from agency.desk import set_link_note

        def fn(owner, body):
            set_link_note(owner, link_id, body.get("note") or "", by=owner)
        return await _write(request, fn)

    # --- The ledger ---------------------------------------------------------

    @router.post("/ledger/{move_id}/archive")
    async def post_move_archive(request: Request, move_id: int):
        from agency.desk import archive_move

        def fn(owner, body):
            archive_move(owner, move_id, archived=bool(body.get("archived", True)))
        return await _write(request, fn)

    @router.put("/ledger/marker")
    async def put_ledger_marker(request: Request):
        from agency.desk import set_read_marker

        def fn(owner, body):
            set_read_marker(owner, _int(body.get("move_id"), "move_id", allow_none=True))
        return await _write(request, fn)

    # --- Scraps -------------------------------------------------------------

    @router.post("/scraps/{scrap_id}/file")
    async def post_scrap_file(request: Request, scrap_id: int):
        from agency.desk import file_scrap

        def fn(owner, body):
            file_scrap(owner, scrap_id,
                       _int(body.get("thread_id"), "thread_id", allow_none=True),
                       filed_by=owner)
        return await _write(request, fn)

    @router.delete("/scraps/{scrap_id}")
    async def delete_scrap_route(request: Request, scrap_id: int):
        from agency.desk import delete_scrap

        def fn(owner, body):
            delete_scrap(owner, scrap_id, by=owner)
        return await _write(request, fn)

    # --- Links --------------------------------------------------------------

    @router.post("/links")
    async def post_link(request: Request):
        from agency.desk import add_link

        def fn(owner, body):
            add_link(owner, body.get("url"),
                     thread_id=_int(body.get("thread_id"), "thread_id", allow_none=True),
                     label=body.get("label"))
        return await _write(request, fn)

    @router.delete("/links/{link_id}")
    async def delete_link_route(request: Request, link_id: int):
        from agency.desk import remove_link

        def fn(owner, body):
            remove_link(owner, link_id, by=owner)
        return await _write(request, fn)

    return router
