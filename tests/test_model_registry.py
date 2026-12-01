"""
Guard for docs/reference/MODEL_CALL_REGISTRY.md.

The registry exists so a model deprecation five years from now can find every
place an ID is written down. It only works if it is complete, so this test
scans the tree and fails when:

  1. a source file (outside tests/, docs/, blog/) contains a quoted
     `claude-*` or `gemini-*` literal and the registry never names that file;
  2. `config.py` defines a `*MODEL*` knob the registry never names;
  3. `llm/router.py` defines a TaskType the registry never names.

Adding a model reference without registering it is meant to break the build.

Run: python -m pytest tests/test_model_registry.py
"""

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

REGISTRY = _REPO_ROOT / "docs" / "reference" / "MODEL_CALL_REGISTRY.md"

_LITERAL = re.compile(r"""["'](?:claude|gemini)-[a-z0-9.\-]+["']""")
_SCAN_SUFFIXES = {".py", ".js", ".toml", ".example", ".sh", ".yml", ".yaml", ".html"}
_SKIP_DIRS = {"tests", "docs", "blog", "node_modules", ".git", "__pycache__",
              "venv", ".venv", "data", "logs"}


def _registry_text() -> str:
    assert REGISTRY.exists(), f"{REGISTRY} is missing"
    return REGISTRY.read_text(encoding="utf-8")


def _source_files():
    for path in _REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(_REPO_ROOT)
        if rel.parts[0] in _SKIP_DIRS:
            continue
        if path.suffix in _SCAN_SUFFIXES or path.name.endswith(".example"):
            yield rel


def _files_with_model_literals():
    found = {}
    for rel in _source_files():
        try:
            text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        hits = sorted(set(m.group(0).strip("\"'") for m in _LITERAL.finditer(text)))
        if hits:
            found[rel.as_posix()] = hits
    return found


def test_every_file_with_a_model_literal_is_registered():
    registry = _registry_text()
    missing = {f: ids for f, ids in _files_with_model_literals().items()
               if f"`{f}`" not in registry}
    assert not missing, (
        "Model ID literals in files the registry does not list — add a row to "
        "docs/reference/MODEL_CALL_REGISTRY.md §3:\n"
        + "\n".join(f"  {f}: {ids}" for f, ids in sorted(missing.items()))
    )


def test_every_config_model_knob_is_registered():
    registry = _registry_text()
    src = (_REPO_ROOT / "config.py").read_text(encoding="utf-8")
    # Every module-level UPPER_CASE assignment whose name contains MODEL,
    # including names that START with it (MODEL_PRICES) — a prefix-required
    # regex silently skipped those.
    names = re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", src, re.M)
    knobs = sorted({n for n in names if "MODEL" in n})
    assert "MODEL_PRICES" in knobs, "scan must see names that start with MODEL"
    assert knobs, "no *MODEL* knobs found in config.py — scan regex broken?"
    missing = [k for k in knobs if f"`{k}`" not in registry]
    assert not missing, (
        "config.py *MODEL* knobs the registry does not list — add to §2:\n  "
        + ", ".join(missing)
    )


def test_every_task_type_is_registered():
    registry = _registry_text()
    src = (_REPO_ROOT / "llm" / "router.py").read_text(encoding="utf-8")
    body = src[src.index("class TaskType"):]
    body = body[:body.index("\nclass ", 1)]
    members = re.findall(r"^\s+([A-Z_]+)\s*=\s*\"", body, re.M)
    assert members, "no TaskType members parsed — router layout changed?"
    missing = [m for m in members if f"`TaskType.{m}`" not in registry]
    assert not missing, (
        "TaskType members the registry does not list — add a call-site row to §1:\n  "
        + ", ".join(missing)
    )


def test_registry_scan_actually_sees_config():
    """Self-check: config.py is the one file guaranteed to carry literals. If
    the scanner ever stops seeing it, the other tests are passing vacuously."""
    assert "config.py" in _files_with_model_literals()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
