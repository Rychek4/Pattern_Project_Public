#!/usr/bin/env bash
# Pattern installer for Linux (a home computer).
#
#   ./install.sh
#
# Creates a private Python environment in ./venv, installs the libraries,
# then asks a few questions. Safe to run again: it keeps your settings.
#
# For a rented server (VPS) use  sudo ./deploy/setup.sh  instead.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '%s\n' "$*"; }

# --- Find a supported Python (3.11, 3.12 or 3.13) --------------------------
PY=""
for candidate in python3.12 python3.11 python3.13 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
        if "$candidate" -c 'import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 13) else 1)' 2>/dev/null; then
            PY="$candidate"
            break
        fi
    fi
done
if [ -z "$PY" ]; then
    say "Pattern needs Python 3.11, 3.12 or 3.13, and none was found."
    say "On Ubuntu or Debian:  sudo apt install python3 python3-venv"
    say "On Fedora:            sudo dnf install python3"
    exit 1
fi
say "Using $("$PY" --version) ($(command -v "$PY"))"

# --- Virtual environment ----------------------------------------------------
if [ ! -x venv/bin/python ]; then
    say "Creating the Python environment in ./venv ..."
    if ! "$PY" -m venv venv; then
        say ""
        say "Could not create the environment. On Ubuntu or Debian this usually means"
        say "the venv module is missing:  sudo apt install python3-venv"
        exit 1
    fi
fi
venv/bin/python -m pip install --quiet --upgrade pip

# --- Libraries --------------------------------------------------------------
say "Installing libraries. This downloads about 1 GB and takes several minutes."
if [ "${PATTERN_GPU:-0}" != "1" ] && ! venv/bin/python -c 'import torch' 2>/dev/null; then
    # The default Linux build of PyTorch bundles GPU libraries (several GB)
    # that Pattern does not need. Prefer the CPU-only build; if that download
    # is unavailable, the normal one is installed in the next step instead.
    venv/bin/python -m pip install --quiet torch --index-url https://download.pytorch.org/whl/cpu \
        || say "(CPU-only PyTorch was not available; using the standard build.)"
fi
venv/bin/python -m pip install --quiet -r requirements.txt
chmod +x pattern

# --- Questions --------------------------------------------------------------
if [ "${PATTERN_SKIP_SETUP:-0}" = "1" ]; then
    say "Libraries installed. Skipping the questions (PATTERN_SKIP_SETUP=1)."
    exit 0
fi
exec venv/bin/python -m installer setup "$@"
