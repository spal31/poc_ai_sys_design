"""Shared script bootstrap: import path and gitignored `.env` loading (never overrides real env vars)."""

import os
import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL_ROOT))

import incident_eval  # noqa: E402,F401  (puts incident-agents on sys.path)


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_env() -> None:
    for folder in (EVAL_ROOT, EVAL_ROOT.parent / "incident-agents", EVAL_ROOT.parent):
        load_dotenv(folder / ".env")
