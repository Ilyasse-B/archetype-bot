"""
local cache for youtube / tiktok / instagram card extracts.

same idea as the x cache: a hit skips the network for a later coin.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

# videos and posts stay. profiles can change, so those expire.
_POST_TTL_OK = None
_PROFILE_TTL_OK = 24 * 3600.0
_FAIL_TTL = 3600.0


def ensure_social_cache_table(ledger_path: Path) -> None:
    """idempotent table create on the trading ledger."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS social_cache (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT,
                ok INTEGER NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def social_cache_get(
    cache_key: str,
    *,
    ledger_path: Path | None,
    kind: str,
) -> dict[str, Any] | None:
    """return a fresh cache row, or none."""
    key = (cache_key or "").strip()
    if not key or ledger_path is None:
        return None
    ensure_social_cache_table(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT payload_json, ok, updated_at FROM social_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    age = time.time() - float(row["updated_at"] or 0.0)
    ok = bool(row["ok"])
    if ok:
        ttl = _PROFILE_TTL_OK if kind == "profile" else _POST_TTL_OK
        if ttl is not None and age > ttl:
            return None
    elif age > _FAIL_TTL:
        return None
    raw = row["payload_json"]
    if not isinstance(raw, str) or not raw.strip():
        return {"ok": ok, "payload": None}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": ok, "payload": None}
    return {"ok": ok, "payload": payload}


def social_cache_put(
    cache_key: str,
    payload: dict[str, Any] | None,
    *,
    ok: bool,
    ledger_path: Path | None,
) -> None:
    """store one extract, or a miss."""
    key = (cache_key or "").strip()
    if not key or ledger_path is None:
        return
    ensure_social_cache_table(ledger_path)
    body = json.dumps(payload) if isinstance(payload, dict) else None
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            """
            INSERT INTO social_cache (cache_key, payload_json, ok, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json=excluded.payload_json,
                ok=excluded.ok,
                updated_at=excluded.updated_at
            """,
            (key, body, 1 if ok else 0, time.time()),
        )
        conn.commit()
