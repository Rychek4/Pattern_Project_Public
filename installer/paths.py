"""Where things live. Mirrors config.py without importing it (config reads
the environment at import, and the wizard has to write .env first)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DATA_DIR = ROOT / "data"
LOGS_DIR = ROOT / "logs"
PID_FILE = DATA_DIR / "pattern.pid"
STOP_REQUEST_FILE = DATA_DIR / "stop.request"
OUTPUT_LOG = LOGS_DIR / "pattern.out.log"
