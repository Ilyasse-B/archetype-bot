"""
agent_rejects + agent_reviews in trading_ledger.db.

rejects = tossed forever (for now).
reviews = left aside (exited) or traded — history without calling it a reject.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from archetype.execution.ledger import add_missing_columns

# the agent's 0..1 rating at the moment it rejected, and why. null for rejects it never rated
_REJECT_COLS = {
    "rating": "REAL",
    "rating_reasoning": "TEXT",
    "name": "TEXT",
    "symbol": "TEXT",
    "reject_kind": "TEXT",
    "thesis": "TEXT",
    "model": "TEXT",
    "provider": "TEXT",
    "run_id": "TEXT",
    "session_id": "TEXT",
    "mcap_usd": "REAL",
    "rating_history": "TEXT",
    "narrative": "TEXT",
    "tools_used": "TEXT",
    "search_started_at": "REAL",
}

# one post-trade / post-reject / post-timeout watch
_WATCH_COLS = {
    "session_id": "TEXT",
    "mint": "TEXT",
    "kind": "TEXT",
    "round_id": "INTEGER",
    "reject_id": "INTEGER",
    "migration_price_sol": "REAL",
    "floor_price_sol": "REAL",
    "started_at": "REAL",
    "deadline_at": "REAL",
    "ended_at": "REAL",
    "entry_mcap_usd": "REAL",
    "peak_mcap_usd": "REAL",
    "peak_profit_pct": "REAL",
    "trough_mcap_usd": "REAL",
    "trough_profit_pct": "REAL",
    "end_mcap_usd": "REAL",
    "end_reason": "TEXT",
    "price_source": "TEXT",
    "status": "TEXT",
}


def ensure_agent_tables(ledger_path: Path) -> None:
    """idempotent create for rejects + reviews."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_rejects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mint TEXT NOT NULL,
                reasoning TEXT NOT NULL,
                decision TEXT NOT NULL,
                agent_log TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        add_missing_columns(conn, "agent_rejects", _REJECT_COLS)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mint TEXT NOT NULL,
                backlog_id INTEGER,
                outcome TEXT NOT NULL,
                coin_info TEXT,
                notes TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS post_watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                mint TEXT NOT NULL,
                kind TEXT,
                round_id INTEGER,
                reject_id INTEGER,
                migration_price_sol REAL,
                floor_price_sol REAL,
                started_at REAL,
                deadline_at REAL,
                ended_at REAL,
                entry_mcap_usd REAL,
                peak_mcap_usd REAL,
                peak_profit_pct REAL,
                trough_mcap_usd REAL,
                trough_profit_pct REAL,
                end_mcap_usd REAL,
                end_reason TEXT,
                price_source TEXT,
                status TEXT
            )
            """
        )
        add_missing_columns(conn, "post_watches", _WATCH_COLS)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reviews_mint ON agent_reviews(mint)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_watches_status ON post_watches(status, session_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reviews_outcome "
            "ON agent_reviews(outcome)"
        )
        conn.commit()


def record_reject(
    ledger_path: Path,
    mint: str,
    *,
    reasoning: str = "manual reject (cli trade stream)",
    decision: str = "reject",
    rating: float | None = None,
    rating_reasoning: str | None = None,
    name: str | None = None,
    symbol: str | None = None,
    reject_kind: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    mcap_usd: float | None = None,
    rating_history: str | None = None,
    narrative: str | None = None,
    tools_used: str | None = None,
    search_started_at: float | None = None,
) -> int:
    """append to agent_rejects; returns row id. decision is reject, or system when the llm was unreachable."""
    ensure_agent_tables(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO agent_rejects (
                mint, reasoning, decision, rating, rating_reasoning,
                name, symbol, reject_kind, model, provider, run_id, session_id,
                mcap_usd, rating_history, narrative, tools_used, search_started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mint,
                reasoning,
                decision,
                rating,
                rating_reasoning,
                name,
                symbol,
                reject_kind,
                model,
                provider,
                run_id,
                session_id,
                mcap_usd,
                rating_history,
                narrative,
                tools_used,
                search_started_at,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def write_reject_thesis(ledger_path: Path, mint: str, thesis: str) -> None:
    """put the reject thesis on the latest reject row for this mint."""
    text = (thesis or "").strip()
    if not text:
        return
    ensure_agent_tables(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            """
            UPDATE agent_rejects SET thesis = ?
            WHERE id = (
                SELECT id FROM agent_rejects
                WHERE mint = ?
                ORDER BY id DESC
                LIMIT 1
            )
            """,
            (text, mint.strip()),
        )
        conn.commit()


def latest_reject(ledger_path: Path, mint: str) -> dict[str, Any] | None:
    """latest reject row for this mint, or None."""
    ensure_agent_tables(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM agent_rejects WHERE mint = ? ORDER BY id DESC LIMIT 1",
            (mint.strip(),),
        ).fetchone()
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def insert_watch(ledger_path: Path, row: dict[str, Any]) -> int:
    """open one post watch. returns the row id."""
    ensure_agent_tables(ledger_path)
    cols = [key for key in _WATCH_COLS if key in row]
    placeholders = ", ".join("?" for _ in cols)
    with sqlite3.connect(ledger_path) as conn:
        cur = conn.execute(
            f"INSERT INTO post_watches ({', '.join(cols)}) VALUES ({placeholders})",
            [row[key] for key in cols],
        )
        conn.commit()
        return int(cur.lastrowid)


def update_watch(ledger_path: Path, watch_id: int, **fields: Any) -> None:
    """patch one watch row. unknown keys are ignored."""
    use = {key: val for key, val in fields.items() if key in _WATCH_COLS}
    if not use:
        return
    ensure_agent_tables(ledger_path)
    sets = ", ".join(f"{key} = ?" for key in use)
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            f"UPDATE post_watches SET {sets} WHERE id = ?",
            list(use.values()) + [int(watch_id)],
        )
        conn.commit()


def open_watches(ledger_path: Path) -> list[dict[str, Any]]:
    """watches that were still open, oldest first."""
    ensure_agent_tables(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM post_watches WHERE status = 'open' ORDER BY id ASC"
        ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


def watch_by_session(ledger_path: Path, session_id: str) -> dict[str, Any] | None:
    """latest watch for this session, or None."""
    ensure_agent_tables(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM post_watches WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def record_review(
    ledger_path: Path,
    mint: str,
    outcome: str,
    *,
    backlog_id: int | None = None,
    coin_info: dict[str, Any] | None = None,
    notes: str | None = None,
) -> int:
    """
    append to agent_reviews.

    outcome: 'exited' (watched then left) or 'traded' (bought at least once).
    """
    ensure_agent_tables(ledger_path)
    info_s = json.dumps(coin_info) if coin_info is not None else None
    with sqlite3.connect(ledger_path) as conn:
        cur = conn.execute(
            "INSERT INTO agent_reviews "
            "(mint, backlog_id, outcome, coin_info, notes) "
            "VALUES (?, ?, ?, ?, ?)",
            (mint, backlog_id, outcome, info_s, notes),
        )
        conn.commit()
        return int(cur.lastrowid)
