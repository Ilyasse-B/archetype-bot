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


def mark_parse(data_dir: Path, call_id: str, result: str, error: str = "") -> None:
    """
    set parse on the call line with this id.

    a log failure must not stop the trade.
    """
    if not call_id:
        return
    try:
        folder = log_dir(data_dir)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = folder / f"{day}.jsonl"
        if not path.is_file():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        changed = False
        for i in range(len(lines) - 1, -1, -1):
            try:
                row = json.loads(lines[i])
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("call_id") != call_id:
                continue
            row["parse"] = result
            if error:
                row["parse_error"] = error
            lines[i] = json.dumps(row, ensure_ascii=False, default=str)
            changed = True
            break
        if changed:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        log.warning("cloud parse mark failed", exc_info=True)


def clip(text: str, limit: int = 500) -> str:
    """shorten an error body so the log stays readable."""
    raw = (text or "").replace("\n", " ").strip()
    if len(raw) <= limit:
        return raw
    return raw[:limit] + "…"
