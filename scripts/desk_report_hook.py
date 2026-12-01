#!/usr/bin/env python3
"""
Pattern Project - Claude Code reporter (a Stop hook)

Posts a short report to the Desk of your own Pattern instance when a Claude
Code session's turn ends (see docs/guides/DESK_USER_GUIDE.md): the branch,
the last thing the session said, and a link back to the session. Pattern files it under the thread
whose repo link matches, else into the tray for the clerk.

Wired from .claude/settings.json as a Stop hook. Claude Code hands the hook
a JSON object on stdin (session_id, transcript_path, cwd, ...); the last
assistant message is read from the transcript. Two environment variables
make it go, both set in the Claude Code environment's settings (secrets),
never in this repository:

    DESK_REPORT_URL    e.g. https://your-pattern-host/api/desk/report
    DESK_REPORT_TOKEN  the same value as Pattern's DESK_REPORT_TOKEN

Without them the hook does nothing, quietly. It never fails the session:
every path exits 0, network trouble included, and it waits at most ten
seconds. Standard library only, so it runs wherever Claude Code does.

The cloud environment's network policy must allow the Pattern host, or the
post is refused before it leaves the container.
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

MAX_TEXT_CHARS = 2000
TIMEOUT_SECONDS = 10


def _read_stdin() -> dict:
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def _last_assistant_text(transcript_path: str) -> str:
    """The text of the last assistant message in a JSONL transcript."""
    if not transcript_path or not os.path.exists(transcript_path):
        return ""
    last = ""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("type") != "assistant":
                    continue
                message = entry.get("message") or {}
                content = message.get("content")
                parts = []
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            parts.append(str(block.get("text") or ""))
                text = "\n".join(p for p in parts if p).strip()
                if text:
                    last = text
    except OSError:
        return ""
    return last


def _git(cwd: str, *args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args], cwd=cwd or None, capture_output=True, text=True,
            timeout=5, check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _repo_from_remote(remote: str) -> str:
    """'git@github.com:Owner/Repo.git' or an https URL -> 'Owner/Repo'."""
    remote = remote.strip()
    if not remote:
        return ""
    tail = remote.split("github.com", 1)[-1] if "github.com" in remote else ""
    tail = tail.lstrip(":/")
    if tail.endswith(".git"):
        tail = tail[:-4]
    parts = [p for p in tail.split("/") if p]
    return "/".join(parts[:2]) if len(parts) >= 2 else ""


def _web_session_id(hook_input: dict, env: dict) -> str:
    """The id in the address bar, "session_01…". In a cloud session Claude
    Code exposes it as CLAUDE_CODE_REMOTE_SESSION_ID with a short internal
    prefix in place of "session"; the body after the underscore is the same,
    so the link is rebuilt from it. The hook's own session_id is the CLI's
    internal uuid, which claude.ai/code does not resolve: accepted only if
    it already has the web shape. Else nothing; a report with no link is
    still a report."""
    remote = str(env.get("CLAUDE_CODE_REMOTE_SESSION_ID") or "").strip()
    if "_" in remote:
        body = remote.split("_", 1)[1]
        if body:
            return "session_" + body
    own = str(hook_input.get("session_id") or "").strip()
    if own.startswith("session_"):
        return own
    return ""


def build_report(hook_input: dict, env: dict) -> dict:
    cwd = hook_input.get("cwd") or os.getcwd()
    session_id = _web_session_id(hook_input, env)
    text = _last_assistant_text(str(hook_input.get("transcript_path") or ""))
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS - 1].rstrip() + "…"
    # symbolic-ref first: it names the branch even before its first commit,
    # where rev-parse has nothing to resolve. Detached HEAD falls through to
    # the short commit id.
    branch = (_git(cwd, "symbolic-ref", "--short", "-q", "HEAD")
              or _git(cwd, "rev-parse", "--short", "HEAD"))
    repo = _repo_from_remote(_git(cwd, "remote", "get-url", "origin"))
    first_line = text.split("\n", 1)[0].strip() if text else ""
    title = first_line[:160] if first_line else f"Session on {branch or 'a branch'} finished"
    url = ""
    base = env.get("DESK_REPORT_SESSION_URL_BASE", "https://claude.ai/code/")
    if session_id:
        url = base.rstrip("/") + "/" + session_id
    return {
        "source": "claude code",
        "title": title,
        "text": text,
        "url": url,
        "repo": repo,
        "branch": branch,
        # Sticky filing keys on this; fall back to the internal id so later
        # reports from the same session still follow the first one.
        "session_id": session_id or str(hook_input.get("session_id") or ""),
    }


def post_report(url: str, token: str, report: dict) -> int:
    data = json.dumps(report).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        return int(resp.status)


def main() -> int:
    env = os.environ
    url = env.get("DESK_REPORT_URL", "").strip()
    token = env.get("DESK_REPORT_TOKEN", "").strip()
    if not url or not token:
        return 0
    hook_input = _read_stdin()
    # A Stop hook can itself prompt another turn; don't report twice for one
    # ending when Claude Code says a stop hook is already in play.
    if hook_input.get("stop_hook_active"):
        return 0
    try:
        report = build_report(hook_input, env)
        if not report["text"] and not report["title"]:
            return 0
        post_report(url, token, report)
    except (urllib.error.URLError, OSError, ValueError) as e:
        sys.stderr.write(f"desk_report_hook: not delivered ({e.__class__.__name__})\n")
    except Exception as e:  # never fail the session over a status line
        sys.stderr.write(f"desk_report_hook: {e.__class__.__name__}: {e}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
