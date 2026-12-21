"""
write one finished cloud coin as a training record.

the calls stay separate and in order. the thesis is the last item.
a write failure is logged and does not undo the trade.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from archetype.agent.store import latest_reject, watch_by_session

log = logging.getLogger("archetype.training")

# tests can point this at a temp dir. none means data_dir/training
TRAINING_DIR: Path | None = None


def training_root(data_dir: Path) -> Path:
    """where coin and watch json files go."""
    if TRAINING_DIR is not None:
        return TRAINING_DIR
    return Path(data_dir) / "training"


def coins_dir(data_dir: Path) -> Path:
    """one json file per finished cloud session."""
    return training_root(data_dir) / "coins"


def watches_dir(data_dir: Path) -> Path:
    """one json file per finished watch."""
    return training_root(data_dir) / "watches"


def write_coin_record(
    data_dir: Path,
    *,
    mint: str,
    session_id: str,
    model: str,
    outcome: dict[str, Any],
    calls: list[dict[str, Any]],
) -> Path | None:
    """
    write data/training/coins/<session_id>.json.

    returns the path, or None if the write failed.
    """
    if not session_id:
        return None
    try:
        folder = coins_dir(data_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{session_id}.json"
        payload = {
            "mint": mint,
            "session_id": session_id,
            "model": model,
            "outcome": outcome,
            "calls": calls,
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return path
    except Exception:  # noqa: BLE001
        log.warning("coin record write failed %s", session_id, exc_info=True)
        return None


def attach_post_outcome(data_dir: Path, session_id: str, watch: dict[str, Any]) -> None:
    """copy a finished watch onto the coin record, if that file already exists."""
    if not session_id:
        return
    try:
        path = coins_dir(data_dir) / f"{session_id}.json"
        if not path.is_file():
            return
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return
        payload["post_outcome"] = watch
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        log.warning("post outcome not copied %s", session_id, exc_info=True)


def write_watch_file(data_dir: Path, session_id: str, watch: dict[str, Any]) -> None:
    """write data/training/watches/<session_id>.json."""
    if not session_id:
        return
    try:
        folder = watches_dir(data_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{session_id}.json"
        path.write_text(
            json.dumps(watch, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        log.warning("watch file write failed %s", session_id, exc_info=True)


def trade_outcome(ledger_path: Path, round_id: int) -> dict[str, Any]:
    """adjacent trade facts for the coin record."""
    with sqlite3.connect(ledger_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM trade_rounds WHERE id = ?", (int(round_id),)
        ).fetchone()
    if row is None:
        return {"kind": "trade", "round_id": int(round_id)}
    return {
        "kind": "trade",
        "round_id": int(round_id),
        "pnl_pct": row["pnl_pct"],
        "pnl_sol": row["pnl_sol"],
        "time_held_seconds": row["time_held_seconds"],
        "exit_reason": row["exit_reason"] if "exit_reason" in row.keys() else None,
        "entry_fdv_usd": row["entry_fdv_usd"],
        "exit_fdv_usd": row["exit_fdv_usd"],
        "rating_initial": row["rating_initial"] if "rating_initial" in row.keys() else None,
        "rating_final": row["rating_final"] if "rating_final" in row.keys() else None,
    }


def reject_outcome(ledger_path: Path, mint: str, kind: str) -> dict[str, Any]:
    """adjacent reject facts for the coin record."""
    row = latest_reject(ledger_path, mint) or {}
    outcome_kind = "reject" if kind == "agent" else kind
    return {
        "kind": outcome_kind,
        "reject_id": row.get("id"),
        "reject_kind": row.get("reject_kind") or kind,
        "reasoning": row.get("reasoning"),
        "mcap_usd": row.get("mcap_usd"),
        "rating": row.get("rating"),
        "thesis": row.get("thesis"),
    }


def finished_watch(ledger_path: Path, session_id: str) -> dict[str, Any] | None:
    """watch row for this session, if one exists."""
    return watch_by_session(ledger_path, session_id)
