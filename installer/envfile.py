"""Read and update a .env file without disturbing lines we do not own."""

import os
import re
from pathlib import Path
from typing import Dict

_KEY_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def _quote(value: str) -> str:
    """Quote a value only when python-dotenv would otherwise misread it."""
    if value == "" or re.fullmatch(r"[A-Za-z0-9_./:@+,=-]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    # An unquoted value ends at an inline comment.
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def read_env(path: Path) -> Dict[str, str]:
    """Active KEY=value pairs. utf-8-sig drops a byte-order mark, which
    Notepad adds and which would otherwise hide the first key."""
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _KEY_LINE.match(line)
        if m:
            values[m.group(1)] = _unquote(m.group(2))
    return values


def has_bom(path: Path) -> bool:
    try:
        return path.read_bytes().startswith(b"\xef\xbb\xbf")
    except OSError:
        return False


def update_env(path: Path, values: Dict[str, str], header: str = "") -> None:
    """Set each key: replace its existing line in place, or append it.

    Comments, blank lines and keys not named are left exactly as they were.
    The file is written as UTF-8 without a byte-order mark and, where the
    platform supports it, readable only by its owner.
    """
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    if not lines and header:
        lines = header.rstrip("\n").splitlines() + [""]
    remaining = dict(values)
    out = []
    for line in lines:
        m = None if line.lstrip().startswith("#") else _KEY_LINE.match(line)
        if m and m.group(1) in remaining:
            key = m.group(1)
            out.append(f"{key}={_quote(remaining.pop(key))}")
        else:
            out.append(line)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        for key, value in remaining.items():
            out.append(f"{key}={_quote(value)}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
