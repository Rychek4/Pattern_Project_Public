"""
Pattern Project - The Desk's live status

A pull request chip on the desk knows its state. This module asks GitHub's REST API, read-only and outbound
only, and writes what it learns into desk_links.status, where the read
model hands it to the card.

Posture:
- Every request here is a GET. There is no code path that writes to
  GitHub, so a merge, an approval or a comment can never originate here.
- The token (config.DESK_GITHUB_TOKEN) is optional and read only. It is
  read from config at request time, never stored on an object the AI can
  reach, and never appears in any prompt or any text the model sees. The AI
  sees chip state the way it sees a scrap: as words on the desk.
- Unauthenticated GitHub allows sixty requests an hour per address, which
  is why the worker is slow by default and only runs while the owner is
  connected (the gate lives in the worker, injected from the web layer).
- Nothing here raises past its boundary: an unreachable API leaves the
  old status standing with an error note; a 404 or a 401/403 is recorded
  as "unavailable" with a one-word reason.

Summarised status, as stored and as the card reads it:

    {"state": "open" | "draft" | "merged" | "closed" | "unavailable",
     "checks": "green" | "red" | "pending" | "none" | null,
     "title": "...", "reason": "token" | "missing" | "network" | null,
     "fetched_at": iso}
"""

import json
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import config
from core.logger import log_error, log_info

API = "https://api.github.com"
TIMEOUT_SECONDS = 10
_PR_URL = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/pull/(\d+)", re.I)

Fetch = Callable[[str], Tuple[int, Any]]   # url -> (status code, decoded JSON or None)


def pr_ref(url: str) -> Optional[Tuple[str, str, int]]:
    m = _PR_URL.match(str(url or "").strip())
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


def _token() -> str:
    return str(getattr(config, "DESK_GITHUB_TOKEN", "") or "").strip()


def http_get(url: str) -> Tuple[int, Any]:
    """One GET against the API. Returns (status, json). Network trouble is
    reported as status 0. Only ever called with API URLs built here."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pattern-desk/1.0 (read-only status)",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = resp.read()
            try:
                return int(resp.status), json.loads(raw.decode("utf-8")) if raw else None
            except ValueError:
                return int(resp.status), None
    except urllib.error.HTTPError as e:
        return int(e.code), None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


_BAD_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}


def _summarize_runs(runs: List[Dict[str, Any]]) -> Optional[str]:
    """Check runs and workflow runs share a shape: status, conclusion."""
    if not runs:
        return None
    if any((r.get("status") != "completed") for r in runs):
        return "pending"
    if any((r.get("conclusion") in _BAD_CONCLUSIONS) for r in runs):
        return "red"
    return "green"


def summarize_checks(check_runs: Optional[Dict[str, Any]],
                     combined_status: Optional[Dict[str, Any]],
                     workflow_runs: Optional[Dict[str, Any]] = None) -> str:
    """'green' | 'red' | 'pending' | 'none', from the first source that has
    anything to say: the check-runs API, then GitHub Actions workflow runs
    for the same commit (what a fine-grained token can read with Actions:
    read-only, since "Checks" is an app permission the token UI does not
    offer), then the older commit-status API."""
    verdict = _summarize_runs((check_runs or {}).get("check_runs") or [])
    if verdict:
        return verdict
    verdict = _summarize_runs((workflow_runs or {}).get("workflow_runs") or [])
    if verdict:
        return verdict
    state = (combined_status or {}).get("state")
    if state == "success":
        return "green"
    if state in ("failure", "error"):
        return "red"
    if state == "pending" and (combined_status or {}).get("total_count"):
        return "pending"
    return "none"


def fetch_pr_status(url: str, fetch: Fetch = http_get,
                    now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The summarised status for one pull request URL, or None when the URL
    is not a pull request. Never raises."""
    ref = pr_ref(url)
    if ref is None:
        return None
    owner, repo, number = ref
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    try:
        code, pr = fetch(f"{API}/repos/{owner}/{repo}/pulls/{number}")
    except Exception as e:
        log_error(f"Desk status: fetch raised for {url}: {e}")
        code, pr = 0, None
    if code == 0:
        return {"state": "unavailable", "checks": None, "title": None,
                "reason": "network", "fetched_at": stamp}
    if code in (401, 403):
        return {"state": "unavailable", "checks": None, "title": None,
                "reason": "token", "fetched_at": stamp}
    if code != 200 or not isinstance(pr, dict):
        return {"state": "unavailable", "checks": None, "title": None,
                "reason": "missing", "fetched_at": stamp}

    if pr.get("merged") or pr.get("merged_at"):
        state = "merged"
    elif pr.get("state") == "closed":
        state = "closed"
    elif pr.get("draft"):
        state = "draft"
    else:
        state = "open"

    checks: Optional[str] = None
    sha = ((pr.get("head") or {}).get("sha")) if state in ("open", "draft") else None
    if sha:
        try:
            # Three sources, cheapest first, stopping at the first that has
            # anything: check runs (needs a permission personal tokens cannot
            # carry, so often 403), then Actions workflow runs for the head
            # commit (Actions: read-only), then legacy commit statuses.
            _, runs = fetch(f"{API}/repos/{owner}/{repo}/commits/{sha}/check-runs")
            runs = runs if isinstance(runs, dict) else None
            workflow = combined = None
            if not (runs or {}).get("check_runs"):
                _, workflow = fetch(
                    f"{API}/repos/{owner}/{repo}/actions/runs?head_sha={sha}&per_page=50")
                workflow = workflow if isinstance(workflow, dict) else None
                if not (workflow or {}).get("workflow_runs"):
                    _, combined = fetch(f"{API}/repos/{owner}/{repo}/commits/{sha}/status")
                    combined = combined if isinstance(combined, dict) else None
            checks = summarize_checks(runs, combined, workflow)
        except Exception as e:
            log_error(f"Desk status: checks fetch raised for {url}: {e}")
            checks = None

    title = " ".join(str(pr.get("title") or "").split())[:160] or None
    # What the flow view carries on the chip beyond state: when it reached
    # this state (`since`), its head branch (how a reopened PR is tied to
    # the one it replaces), and the first line of its description.
    since = {"merged": pr.get("merged_at"), "closed": pr.get("closed_at")}.get(state) or pr.get("created_at")
    branch = ((pr.get("head") or {}).get("ref")) or None
    summary = None
    for line in str(pr.get("body") or "").splitlines():
        line = " ".join(line.strip().lstrip("#").split())
        if line and not line.startswith("<!--") and not line.startswith("```"):
            summary = line[:200]
            break
    return {"state": state, "checks": checks, "title": title, "reason": None,
            "fetched_at": stamp, "since": since, "branch": branch, "summary": summary}


# ---------------------------------------------------------------------------
# Refreshing the desk's links
# ---------------------------------------------------------------------------

def _due(status_at: Any, poll_seconds: int, now: datetime) -> bool:
    if not status_at:
        return True
    try:
        then = datetime.fromisoformat(str(status_at))
    except ValueError:
        return True
    return (now - then).total_seconds() >= poll_seconds


def refresh_pr_links(owner: str, fetch: Fetch = http_get,
                     now: Optional[datetime] = None,
                     force: bool = False) -> int:
    """Refresh every due pull request chip on the owner's desk: links of
    kind github_pr on unarchived threads and on the quick row. Returns how
    many links changed status. Merged and closed pull requests are final
    and are not asked again."""
    from core.database import get_database
    now = now or datetime.now()
    poll = int(getattr(config, "DESK_STATUS_POLL_SECONDS", 600))
    db = get_database()
    rows = db.execute(
        """
        SELECT l.id, l.url, l.status, l.status_at, l.thread_id, l.label
        FROM desk_links l
        LEFT JOIN desk_threads t ON t.id = l.thread_id
        WHERE l.owner = ? AND l.kind = 'github_pr'
          AND (l.thread_id IS NULL OR t.archived_at IS NULL)
        ORDER BY l.id
        """,
        (owner,), fetch=True,
    ) or []
    changed = 0
    for row in rows:
        old = None
        if row.get("status"):
            try:
                old = json.loads(row["status"])
            except (TypeError, ValueError):
                old = None
        if not force and old and old.get("state") in ("merged", "closed"):
            continue
        if not force and not _due(row.get("status_at"), poll, now):
            continue
        new = fetch_pr_status(row["url"], fetch=fetch, now=now)
        if new is None:
            continue
        if new["state"] == "unavailable" and new["reason"] == "network" and old:
            # Keep what we knew; note that it could not be refreshed.
            new = {**old, "reason": "network", "fetched_at": new["fetched_at"]}
        stamp = now.isoformat(timespec="seconds")
        db.execute(
            "UPDATE desk_links SET status = ?, status_at = ? WHERE id = ? AND owner = ?",
            (json.dumps(new), stamp, int(row["id"]), owner),
        )
        comparable = {k: v for k, v in new.items() if k != "fetched_at"}
        was = {k: v for k, v in (old or {}).items() if k != "fetched_at"}
        if comparable != was:
            changed += 1
        # A state change is a move on the desk, by GitHub: the ledger reads
        # "github merged PR 12" the way it reads "ai filed scrap 12".
        old_state = (old or {}).get("state")
        if new.get("state") not in (None, "unavailable") and new["state"] != old_state:
            from agency.desk import _record_move, MOVE_BY_GITHUB
            _record_move(owner, "link", int(row["id"]), "pr_" + new["state"], MOVE_BY_GITHUB,
                         thread_id=row.get("thread_id"), from_text=old_state, to_text=new["state"],
                         detail=new.get("title") or row.get("label"), now=now)
    return changed


class DeskStatusWorker:
    """A slow daemon thread, the WatchWorker's shape: every tick, if the
    owner is connected and anything is due, refresh and tell the web layer
    when something changed. The two callables are injected so this module
    never imports the web server."""

    def __init__(self, is_owner_connected: Callable[[str], bool],
                 on_change: Callable[[], None],
                 tick_seconds: Optional[float] = None):
        self._is_owner_connected = is_owner_connected
        self._on_change = on_change
        self.tick_seconds = float(tick_seconds or getattr(config, "DESK_STATUS_TICK_SECONDS", 30))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="DeskStatusWorker")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5.0)

    def tick(self) -> int:
        """One round. Returns how many links changed (0 when skipped)."""
        if not getattr(config, "DESK_STATUS_ENABLED", True):
            return 0
        from agency.desk import desk_owner
        owner = desk_owner()
        try:
            if not self._is_owner_connected(owner):
                return 0
            changed = refresh_pr_links(owner)
        except Exception as e:
            log_error(f"Desk status: tick failed: {e}")
            return 0
        if changed:
            log_info(f"Desk status: {changed} pull request chip(s) changed", prefix="🗂️")
            try:
                self._on_change()
            except Exception as e:
                log_error(f"Desk status: on_change failed: {e}")
        return changed

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.tick()
            self._stop_event.wait(self.tick_seconds)


_worker: Optional[DeskStatusWorker] = None


def start_desk_status(is_owner_connected: Callable[[str], bool],
                      on_change: Callable[[], None]) -> DeskStatusWorker:
    global _worker
    if _worker is None:
        _worker = DeskStatusWorker(is_owner_connected, on_change)
    _worker.start()
    return _worker


def stop_desk_status() -> None:
    if _worker is not None:
        _worker.stop()
