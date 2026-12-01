#!/usr/bin/env python3
"""
Validate newspaper feed sources through the production fetcher.

Fetches every source in the newspaper policy file (or any TOML given as an
argument) using agency/feeds/fetcher.py — the same HTTPS gate, size caps,
conditional-GET headers, and parser the FeedWorker uses — and prints a
per-feed report: parse status, entry count, and whether the server supports
conditional GET (ETag/Last-Modified validators), which is what makes hourly
polling nearly free.

Run it on a machine with outbound network access, before adopting a source
list and any time a source starts erroring:

    python scripts/validate_feed_sources.py                  # your policy.toml
    python scripts/validate_feed_sources.py candidate.toml   # a proposed snippet

With no argument it reads the installed policy
(config.NEWSPAPER_DATA_DIR/policy.toml), whatever it currently lists. The
policy ships with no sources; in that case the script says so and exits
cleanly, since there is nothing to validate.

Accepts both the policy schema ([[source]] with url=) and proposal-snippet
spelling ([[sources]] with feed=), so a drafted list can be validated
before it is converted. Read-only: registers nothing, stores nothing.

Exit status: 0 when every listed feed fetches and parses (or none are
listed), 1 when any feed fails, 2 when the file is missing or unreadable.
"""

import sys
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from agency.feeds.fetcher import fetch_feed


class ProbeSource:
    """Bare source shape the fetcher needs; no registry involvement."""

    def __init__(self, name, url):
        self.name = name
        self.url = url
        self.etag = None
        self.last_modified = None


def load_source_defs(path: Path):
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    defs = raw.get("source") or raw.get("sources") or []
    out = []
    for d in defs:
        if not isinstance(d, dict):
            continue
        url = d.get("url") or d.get("feed")
        if d.get("name") and url:
            out.append((d["name"], url, d.get("layer", "?")))
    return out


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    explicit = bool(args)
    path = Path(args[0]) if explicit else (
        Path(config.NEWSPAPER_DATA_DIR) / "policy.toml")
    if not path.exists():
        if explicit:
            print(f"No such file: {path}")
            return 2
        print(f"No policy file at {path} yet — it is created, with no "
              f"sources, the first time the newspaper starts.\n"
              f"No feed sources are configured, so there is nothing to "
              f"validate.")
        return 0
    try:
        defs = load_source_defs(path)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        print(f"Could not read {path}: {e}")
        return 2
    if not defs:
        print(f"No feed sources are configured in {path}, so there is "
              f"nothing to validate.\n"
              f"Add a [[source]] entry (name, url, layer) and run this "
              f"again.")
        return 0

    print(f"Validating {len(defs)} source(s) from {path}\n")
    ok = 0
    for name, url, layer in defs:
        result = fetch_feed(ProbeSource(name, url))
        if result.status == "ok":
            ok += 1
            validators = "cond-GET yes" if (result.etag or result.last_modified) \
                else "cond-GET NO (full fetch each poll)"
            print(f"  OK   {name:40s} [{layer:6s}] {len(result.items):3d} entries, {validators}")
        else:
            print(f"  FAIL {name:40s} [{layer:6s}] {result.error}")
            print(f"       {url}")

    print(f"\n{ok}/{len(defs)} feeds fetch and parse cleanly.")
    return 0 if ok == len(defs) else 1


if __name__ == "__main__":
    sys.exit(main())
