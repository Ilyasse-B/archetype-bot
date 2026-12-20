"""
append one json line per cloud call.

the key never goes in here. error bodies are trimmed.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("archetype.llm.cloud")

# tests point this at a temp dir. none means use the settings data dir.
LOG_DIR: Path | None = None


def log_dir(data_dir: Path) -> Path:
    """where the daily jsonl files go."""
    if LOG_DIR is not None:
        return LOG_DIR
    return data_dir / "llm_calls"


def append_call(data_dir: Path, record: dict[str, Any]) -> None:
    """write one record. a log failure must not kill the think."""
    try:
        folder = log_dir(data_dir)
        folder.mkdir(parents=True, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = folder / f"{day}.jsonl"
        line = json.dumps(record, ensure_ascii=False, default=str)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        log.warning("cloud call log failed", exc_info=True)


def clip(text: str, limit: int = 500) -> str:
    """shorten an error body so the log stays readable."""
    raw = (text or "").replace("\n", " ").strip()
    if len(raw) <= limit:
        return raw
    return raw[:limit] + "…"
