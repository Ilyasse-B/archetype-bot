"""
throw away a coin the last run never finished.

the loop state dies with the process. leftover focus rows mean that
coin was still being thought about. a finished coin has already dropped
those rows, so a watch or a training file on its own is left alone.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from archetype.execution.wallet import ensure_wallet, get_balance, get_position, set_balance
from archetype.llm.memory import FocusMemory

log = logging.getLogger("archetype.interrupt")


def discard_interrupted(data_dir: Path, ledger_path: Path, active_path: Path) -> list[str]:
    """
    on daemon start, drop each coin that still has focus leftovers and never finished.

    returns the mints that were discarded. finished coins, and their watches, stay.
    """
    data_dir = Path(data_dir)
    ledger_path = Path(ledger_path)
    active_path = Path(active_path)
    mints = _leftover_mints(active_path)
    if not mints:
        return []

    memory = FocusMemory(active_path, ledger_path)
    discarded: list[str] = []
    for mint in mints:
        started = _focus_started(active_path, mint)
        if _coin_finished(data_dir, ledger_path, mint, started):
            # close wrote the result, then died before the sliding copy went
            memory.drop_focus(mint)
            log.info("cleared leftover focus for finished coin %s", mint)
            continue
        _discard_coin(data_dir, ledger_path, memory, mint, started)
        discarded.append(mint)
        log.info("discarded interrupted coin %s", mint)
    return discarded


def _leftover_mints(active_path: Path) -> list[str]:
    """mints that still have a sliding copy. empty if the db is not there yet."""
    if not active_path.is_file():
        return []
    found: list[str] = []
    seen: set[str] = set()
    with sqlite3.connect(active_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        queries = []
        if "focus_summary" in tables:
            queries.append("SELECT mint FROM focus_summary")
        if "focus_chat" in tables:
            queries.append("SELECT mint FROM focus_chat")
        if "focus_turns" in tables:
            queries.append("SELECT mint FROM focus_turns")
        if "active_context" in tables:
            queries.append(
                "SELECT entity_key FROM active_context WHERE entity_key IS NOT NULL"
            )
        for sql in queries:
            for (mint,) in conn.execute(sql):
                text = str(mint or "").strip()
                if text and text not in seen:
                    seen.add(text)
                    found.append(text)
    return found


def _focus_started(active_path: Path, mint: str) -> float | None:
    """earliest event time for this focus, as a unix stamp. none if we cannot tell."""
    if not active_path.is_file():
        return None
    with sqlite3.connect(active_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        stamps: list[float] = []
        if "active_context" in tables:
            row = conn.execute(
                "SELECT MIN(timestamp) FROM active_context WHERE entity_key = ?",
                (mint,),
            ).fetchone()
            parsed = _sqlite_time(row[0] if row else None)
            if parsed is not None:
                stamps.append(parsed)
        if "focus_summary" in tables:
            row = conn.execute(
                "SELECT updated_at FROM focus_summary WHERE mint = ?",
                (mint,),
            ).fetchone()
            parsed = _sqlite_time(row[0] if row else None)
            if parsed is not None:
                stamps.append(parsed)
    if not stamps:
        return None
    return min(stamps)


def _coin_finished(
    data_dir: Path, ledger_path: Path, mint: str, started: float | None
) -> bool:
    """true when this pass already wrote a result. leftover rows are then just cleanup."""
    if _coin_record_after(data_dir, mint, started):
        return True
    # start time missing: an open watch whose coin file is already there is a finished pass
    if started is None and _open_watch_has_record(data_dir, ledger_path, mint):
        return True
    if _ledger_finish_after(ledger_path, mint, started):
        return True
    return False


def _open_watch_has_record(data_dir: Path, ledger_path: Path, mint: str) -> bool:
    """open watch plus its coin file means the pass finished and only focus was left."""
    if not ledger_path.is_file():
        return False
    kept = _kept_sessions(data_dir, mint)
    if not kept:
        return False
    with sqlite3.connect(ledger_path) as conn:
        if not _has_table(conn, "post_watches"):
            return False
        rows = conn.execute(
            "SELECT session_id FROM post_watches WHERE mint = ? AND status = 'open'",
            (mint,),
        ).fetchall()
    return any(str(session_id or "") in kept for (session_id,) in rows)


def _coin_record_after(data_dir: Path, mint: str, started: float | None) -> bool:
    """a coin json for this mint written during the leftover focus."""
    folder = data_dir / "training" / "coins"
    if not folder.is_dir():
        return False
    for path in folder.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or str(payload.get("mint") or "") != mint:
            continue
        # no start time means an old file for the same mint is not proof this pass finished
        if started is None:
            continue
        if path.stat().st_mtime + 2 >= started:
            return True
    return False


def _ledger_finish_after(ledger_path: Path, mint: str, started: float | None) -> bool:
    """a reject or a closed round from this pass. an open round is not a finish."""
    if not ledger_path.is_file() or started is None:
        return False
    with sqlite3.connect(ledger_path) as conn:
        if _has_table(conn, "agent_rejects"):
            row = conn.execute(
                "SELECT MAX(timestamp) FROM agent_rejects WHERE mint = ?",
                (mint,),
            ).fetchone()
            stamp = _sqlite_time(row[0] if row else None)
            if stamp is not None and stamp + 2 >= started:
                return True
        if _has_table(conn, "trade_rounds"):
            row = conn.execute(
                """
                SELECT MAX(closed_at) FROM trade_rounds
                WHERE mint = ? AND status != 'open' AND closed_at IS NOT NULL
                """,
                (mint,),
            ).fetchone()
            stamp = _sqlite_time(row[0] if row else None)
            if stamp is not None and stamp + 2 >= started:
                return True
    return False


def _discard_coin(
    data_dir: Path,
    ledger_path: Path,
    memory: FocusMemory,
    mint: str,
    started: float | None,
) -> None:
    """drop the unfinished pass: focus, paper bag, open round, open watch, call lines."""
    memory.drop_focus(mint)
    _unwind_paper(ledger_path, mint)
    kept_sessions = _kept_sessions(data_dir, mint)
    _drop_open_watches(ledger_path, mint, kept_sessions)
    _drop_call_lines(data_dir / "llm_calls", mint, kept_sessions, started)
    _drop_ai_lines(data_dir / "ai_tool_calls.jsonl", mint, started)


def _unwind_paper(ledger_path: Path, mint: str) -> None:
    """put back the SOL still tied up in this bag, then delete the open round."""
    ensure_wallet(ledger_path)
    pos = get_position(ledger_path, mint)
    round_id = pos.round_id if pos is not None else None
    if pos is not None:
        # buys already left the wallet. sells already came back. refund the rest.
        refund = float(pos.bought_sol or 0) - float(pos.sold_sol or 0)
        if refund > 0:
            set_balance(ledger_path, get_balance(ledger_path) + refund)
        with sqlite3.connect(ledger_path) as conn:
            conn.execute("DELETE FROM paper_positions WHERE mint = ?", (mint,))
            conn.commit()
    with sqlite3.connect(ledger_path) as conn:
        if round_id is None and _has_table(conn, "trade_rounds"):
            row = conn.execute(
                """
                SELECT id FROM trade_rounds
                WHERE mint = ? AND status = 'open'
                ORDER BY id DESC LIMIT 1
                """,
                (mint,),
            ).fetchone()
            if row is not None:
                round_id = int(row[0])
        if round_id is not None:
            if _has_table(conn, "trade_fills"):
                conn.execute("DELETE FROM trade_fills WHERE round_id = ?", (int(round_id),))
            if _has_table(conn, "trade_rounds"):
                conn.execute(
                    "DELETE FROM trade_rounds WHERE id = ? AND status = 'open'",
                    (int(round_id),),
                )
            conn.commit()


def _kept_sessions(data_dir: Path, mint: str) -> set[str]:
    """session ids that already have a coin file. those call lines stay."""
    folder = data_dir / "training" / "coins"
    kept: set[str] = set()
    if not folder.is_dir():
        return kept
    for path in folder.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and str(payload.get("mint") or "") == mint:
            sid = str(payload.get("session_id") or path.stem)
            if sid:
                kept.add(sid)
    return kept


def _drop_open_watches(ledger_path: Path, mint: str, kept_sessions: set[str]) -> None:
    """an open watch with no coin file belongs to the pass we are throwing away."""
    if not ledger_path.is_file():
        return
    with sqlite3.connect(ledger_path) as conn:
        if not _has_table(conn, "post_watches"):
            return
        rows = conn.execute(
            "SELECT id, session_id, status FROM post_watches WHERE mint = ?",
            (mint,),
        ).fetchall()
        for watch_id, session_id, status in rows:
            if str(status or "") != "open":
                continue
            sid = str(session_id or "")
            if sid and sid in kept_sessions:
                continue
            conn.execute("DELETE FROM post_watches WHERE id = ?", (int(watch_id),))
        conn.commit()


def _drop_call_lines(
    folder: Path, mint: str, kept_sessions: set[str], started: float | None
) -> None:
    """strip this unfinished pass out of the daily cloud call logs."""
    if not folder.is_dir():
        return
    for path in folder.glob("*.jsonl"):
        _rewrite_jsonl(path, lambda row: not _call_belongs(row, mint, kept_sessions, started))


def _call_belongs(
    row: dict[str, Any], mint: str, kept_sessions: set[str], started: float | None
) -> bool:
    """true when this log line is from the interrupted pass."""
    if str(row.get("mint") or "") != mint:
        return False
    sid = str(row.get("session_id") or "")
    if sid and sid in kept_sessions:
        return False
    if started is None:
        return True
    try:
        stamp = float(row.get("ts"))
    except (TypeError, ValueError):
        return True
    return stamp + 2 >= started


def _drop_ai_lines(path: Path, mint: str, started: float | None) -> None:
    """drop ai-tool lines that name this mint and fall in the unfinished pass."""
    if not path.is_file():
        return

    def keep(row: dict[str, Any]) -> bool:
        blob = json.dumps(row, ensure_ascii=False)
        if mint not in blob:
            return True
        if started is None:
            return False
        stamp = row.get("ts") or row.get("time") or row.get("started_at")
        try:
            return float(stamp) + 2 < started
        except (TypeError, ValueError):
            return False

    _rewrite_jsonl(path, keep)


def _rewrite_jsonl(path: Path, keep) -> None:
    """rewrite one jsonl file, keeping the lines the caller wants."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    kept: list[str] = []
    changed = False
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if isinstance(row, dict) and not keep(row):
            changed = True
            continue
        kept.append(line)
    if not changed:
        return
    text = "\n".join(kept)
    if text:
        text += "\n"
    path.write_text(text, encoding="utf-8")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _sqlite_time(value: Any) -> float | None:
    """sqlite CURRENT_TIMESTAMP is utc with no zone on it."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None
