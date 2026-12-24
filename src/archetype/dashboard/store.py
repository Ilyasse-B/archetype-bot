"""
read-only views of the local ledger, training files, and transcripts.

the dashboard never writes these files.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

WINDOWS = {
    "hour": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "12h": timedelta(hours=12),
    "day": timedelta(hours=24),
    "all": None,
}

# card fields worth showing. the rest of coin_info stays off the page.
_CARD_KEYS = (
    "name",
    "symbol",
    "mint",
    "venue",
    "launchpad",
    "market_cap_usd",
    "migration_mcap_usd",
    "pool_sol_at_migrate",
    "twitter",
    "telegram",
    "website",
    "description",
)


def _connect(path: Path) -> sqlite3.Connection | None:
    """open sqlite read-only. none if the file is missing."""
    if not path.is_file():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    """true when that table exists."""
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _rows(con: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """query into plain dicts."""
    return [dict(row) for row in con.execute(sql, args).fetchall()]


def _parse_time(value: Any) -> datetime | None:
    """sqlite timestamps are utc text. also accept epoch seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text[:26], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _iso(value: Any) -> str | None:
    """utc iso string for the browser, or none."""
    parsed = _parse_time(value)
    if parsed is None:
        return None
    return parsed.isoformat()


def _load_json(path: Path) -> dict[str, Any] | None:
    """read one json object. none if missing or broken."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _coin_info(raw: Any) -> dict[str, Any]:
    """coin_info column is json text."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _card(info: dict[str, Any]) -> dict[str, Any]:
    """small coin card for history and live."""
    card = {key: info.get(key) for key in _CARD_KEYS if info.get(key) not in (None, "")}
    if "mint" not in card and info.get("coin_mint"):
        card["mint"] = info.get("coin_mint")
    return card


def _chat_from_training(record: dict[str, Any]) -> list[dict[str, Any]]:
    """turns from a training coin file. system text stays, the page can fold it."""
    turns: list[dict[str, Any]] = []
    for call in record.get("calls") or []:
        if not isinstance(call, dict):
            continue
        messages = call.get("messages") or []
        by_role = {
            str(msg.get("role")): str(msg.get("content") or "")
            for msg in messages
            if isinstance(msg, dict)
        }
        turns.append(
            {
                "kind": call.get("kind"),
                "step": call.get("step"),
                "phase": call.get("phase"),
                "user": by_role.get("user", ""),
                "assistant": by_role.get("assistant", ""),
                "system": by_role.get("system", ""),
            }
        )
    return turns


def _chat_from_agent_log(raw: Any) -> list[dict[str, Any]]:
    """fallback chat from the ledger agent_log json."""
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    turns: list[dict[str, Any]] = []
    summary = data.get("summary")
    if summary:
        turns.append({"kind": "summary", "assistant": str(summary), "user": "", "system": ""})
    for event in data.get("events") or []:
        if not isinstance(event, dict):
            continue
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        text = payload.get("reasoning") or payload.get("thesis") or json.dumps(payload, ensure_ascii=False)
        turns.append(
            {
                "kind": event.get("kind"),
                "step": event.get("id"),
                "phase": payload.get("phase"),
                "user": "",
                "assistant": str(text or ""),
                "system": "",
            }
        )
    return turns


def _outcome_for_mint(
    con: sqlite3.Connection,
    mint: str,
    after: datetime | None,
) -> dict[str, Any]:
    """latest trade or reject for this mint at or after the pass time."""
    best: dict[str, Any] | None = None
    best_time: datetime | None = None

    if _has_table(con, "trade_rounds"):
        for row in _rows(con, "SELECT * FROM trade_rounds WHERE mint = ? ORDER BY id", (mint,)):
            when = _parse_time(row.get("opened_at") or row.get("closed_at"))
            if after and when and when < after - timedelta(minutes=5):
                continue
            if best_time is None or (when and when >= best_time):
                status = str(row.get("status") or "")
                best = {
                    "outcome": "open" if status == "open" else "traded",
                    "session_id": row.get("session_id"),
                    "round_id": row.get("id"),
                    "reject_id": None,
                    "pnl_sol": row.get("pnl_sol"),
                    "exit_reason": row.get("exit_reason"),
                    "symbol": row.get("symbol"),
                    "name": row.get("name"),
                }
                best_time = when

    if _has_table(con, "agent_rejects"):
        for row in _rows(con, "SELECT * FROM agent_rejects WHERE mint = ? ORDER BY id", (mint,)):
            when = _parse_time(row.get("timestamp"))
            if after and when and when < after - timedelta(minutes=5):
                continue
            if best_time is None or (when and when >= best_time):
                kind = str(row.get("reject_kind") or "reject")
                best = {
                    "outcome": kind,
                    "session_id": row.get("session_id"),
                    "round_id": None,
                    "reject_id": row.get("id"),
                    "pnl_sol": None,
                    "exit_reason": None,
                    "symbol": row.get("symbol"),
                    "name": row.get("name"),
                }
                best_time = when

    if best is None:
        return {
            "outcome": "waiting",
            "session_id": None,
            "round_id": None,
            "reject_id": None,
            "pnl_sol": None,
            "exit_reason": None,
        }
    return best


def focus_card(ledger_path: Path, mint: str) -> dict[str, Any]:
    """name and symbol for the coin the agent is looking at, if we stored the pass."""
    if not mint:
        return {}
    con = _connect(ledger_path)
    if con is None or not _has_table(con, "migration_backlog"):
        return {}
    try:
        row = con.execute(
            "SELECT coin_info FROM migration_backlog WHERE mint = ? ORDER BY id DESC LIMIT 1",
            (mint,),
        ).fetchone()
    finally:
        con.close()
    if row is None:
        return {}
    card = _card(_coin_info(row["coin_info"]))
    return {"name": card.get("name"), "symbol": card.get("symbol")}


def history_list(ledger_path: Path) -> dict[str, Any]:
    """every stored migration, newest first. fails and passes together."""
    con = _connect(ledger_path)
    if con is None:
        return {"ok": True, "items": [], "missing_ledger": True}
    items: list[dict[str, Any]] = []
    try:
        if _has_table(con, "filter_rejects"):
            for row in _rows(con, "SELECT id, mint, reason, timestamp FROM filter_rejects"):
                items.append(
                    {
                        "id": f"fail:{row['id']}",
                        "kind": "failed",
                        "clickable": False,
                        "time": _iso(row.get("timestamp")),
                        "mint": row.get("mint"),
                        "reason": row.get("reason"),
                        "name": None,
                        "symbol": None,
                        "outcome": "failed",
                    }
                )
        if _has_table(con, "migration_backlog"):
            for row in _rows(con, "SELECT id, mint, coin_info, timestamp, consumed FROM migration_backlog"):
                info = _coin_info(row.get("coin_info"))
                passed_at = _parse_time(row.get("timestamp"))
                outcome = _outcome_for_mint(con, str(row.get("mint") or ""), passed_at)
                items.append(
                    {
                        "id": f"pass:{row['id']}",
                        "kind": "passed",
                        "clickable": True,
                        "time": _iso(row.get("timestamp")),
                        "mint": row.get("mint"),
                        "reason": None,
                        "name": info.get("name") or outcome.get("name"),
                        "symbol": info.get("symbol") or outcome.get("symbol"),
                        "outcome": outcome.get("outcome"),
                        "pnl_sol": outcome.get("pnl_sol"),
                        "exit_reason": outcome.get("exit_reason"),
                    }
                )
    finally:
        con.close()

    items.sort(key=lambda item: item.get("time") or "", reverse=True)
    return {"ok": True, "items": items, "missing_ledger": False, "count": len(items)}


def history_detail(
    ledger_path: Path,
    data_dir: Path,
    transcripts_dir: Path,
    item_id: str,
) -> dict[str, Any] | None:
    """one passed coin. failed rows are not opened."""
    if not item_id.startswith("pass:"):
        return None
    try:
        backlog_id = int(item_id.split(":", 1)[1])
    except ValueError:
        return None
    con = _connect(ledger_path)
    if con is None or not _has_table(con, "migration_backlog"):
        return None
    try:
        row = con.execute(
            "SELECT id, mint, coin_info, timestamp, consumed FROM migration_backlog WHERE id = ?",
            (backlog_id,),
        ).fetchone()
        if row is None:
            return None
        info = _coin_info(row["coin_info"])
        mint = str(row["mint"] or "")
        outcome = _outcome_for_mint(con, mint, _parse_time(row["timestamp"]))
        trade = None
        fills: list[dict[str, Any]] = []
        reject = None
        if outcome.get("round_id") and _has_table(con, "trade_rounds"):
            found = con.execute(
                "SELECT * FROM trade_rounds WHERE id = ?",
                (outcome["round_id"],),
            ).fetchone()
            trade = dict(found) if found else None
            if trade and _has_table(con, "trade_fills"):
                fills = _rows(
                    con,
                    "SELECT * FROM trade_fills WHERE round_id = ? ORDER BY id",
                    (trade["id"],),
                )
                for fill in fills:
                    fill["timestamp"] = _iso(fill.get("timestamp"))
        if outcome.get("reject_id") and _has_table(con, "agent_rejects"):
            found = con.execute(
                "SELECT * FROM agent_rejects WHERE id = ?",
                (outcome["reject_id"],),
            ).fetchone()
            reject = dict(found) if found else None
        watch = None
        session_id = outcome.get("session_id")
        if session_id and _has_table(con, "post_watches"):
            found = con.execute(
                "SELECT * FROM post_watches WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            watch = dict(found) if found else None
    finally:
        con.close()

    training = None
    watch_file = None
    if session_id:
        training = _load_json(data_dir / "training" / "coins" / f"{session_id}.json")
        watch_file = _load_json(data_dir / "training" / "watches" / f"{session_id}.json")

    chat: list[dict[str, Any]] = []
    chat_source = "none"
    if training:
        chat = _chat_from_training(training)
        chat_source = "training"
    elif trade and trade.get("agent_log"):
        chat = _chat_from_agent_log(trade.get("agent_log"))
        chat_source = "agent_log"
    elif reject and reject.get("agent_log"):
        chat = _chat_from_agent_log(reject.get("agent_log"))
        chat_source = "agent_log"

    transcript = None
    transcript_path = transcripts_dir / f"{mint}.txt"
    if transcript_path.is_file():
        transcript = transcript_path.read_text(encoding="utf-8", errors="replace")
        if not chat:
            chat_source = "transcript"

    thesis = None
    if trade and trade.get("thesis"):
        thesis = trade.get("thesis")
    elif reject and reject.get("thesis"):
        thesis = reject.get("thesis")
    elif training and isinstance(training.get("outcome"), dict):
        thesis = training["outcome"].get("thesis")

    return {
        "ok": True,
        "id": item_id,
        "mint": mint,
        "time": _iso(row["timestamp"]),
        "card": _card(info),
        "outcome": outcome,
        "trade": _public_trade(trade) if trade else None,
        "fills": fills,
        "reject": _public_reject(reject) if reject else None,
        "watch": watch_file or watch,
        "training_outcome": (training or {}).get("outcome"),
        "chat": chat,
        "chat_source": chat_source,
        "chat_missing": not chat and not transcript,
        "transcript": transcript if not chat else None,
        "thesis": thesis,
    }


def _public_trade(row: dict[str, Any]) -> dict[str, Any]:
    """trade fields the page shows. drop the bulky log."""
    keys = (
        "id",
        "status",
        "name",
        "symbol",
        "pnl_sol",
        "pnl_pct",
        "exit_reason",
        "bought_sol",
        "sold_sol",
        "time_held_seconds",
        "opened_at",
        "closed_at",
        "tp",
        "sl",
        "rating_initial",
        "rating_final",
        "model",
        "session_id",
        "entry_fdv_usd",
        "exit_fdv_usd",
    )
    out = {key: row.get(key) for key in keys}
    out["opened_at"] = _iso(row.get("opened_at"))
    out["closed_at"] = _iso(row.get("closed_at"))
    return out


def _public_reject(row: dict[str, Any]) -> dict[str, Any]:
    """reject fields the page shows."""
    keys = (
        "id",
        "name",
        "symbol",
        "reject_kind",
        "reasoning",
        "rating",
        "model",
        "session_id",
        "mcap_usd",
        "timestamp",
    )
    out = {key: row.get(key) for key in keys}
    out["timestamp"] = _iso(row.get("timestamp"))
    return out


def portfolio(ledger_path: Path, window: str) -> dict[str, Any]:
    """cash, closed pnl for the window, and open position rows."""
    if window not in WINDOWS:
        window = "all"
    con = _connect(ledger_path)
    if con is None:
        return {
            "ok": True,
            "missing_ledger": True,
            "cash_sol": None,
            "window": window,
            "closed_pnl_sol": 0.0,
            "closed_count": 0,
            "closed": [],
            "open": [],
        }
    try:
        cash = None
        if _has_table(con, "paper_wallet"):
            row = con.execute("SELECT sol_balance FROM paper_wallet WHERE id = 1").fetchone()
            cash = float(row["sol_balance"]) if row else None
        closed: list[dict[str, Any]] = []
        if _has_table(con, "trade_rounds"):
            closed = _rows(
                con,
                "SELECT id, name, symbol, mint, pnl_sol, pnl_pct, exit_reason, closed_at "
                "FROM trade_rounds WHERE status = 'closed' ORDER BY closed_at DESC",
            )
        opened: list[dict[str, Any]] = []
        if _has_table(con, "paper_positions"):
            opened = _rows(con, "SELECT * FROM paper_positions ORDER BY id")
        open_rounds: dict[int, dict[str, Any]] = {}
        if _has_table(con, "trade_rounds"):
            for row in _rows(con, "SELECT * FROM trade_rounds WHERE status = 'open'"):
                open_rounds[int(row["id"])] = row
    finally:
        con.close()

    delta = WINDOWS[window]
    cutoff = datetime.now(timezone.utc) - delta if delta else None
    kept: list[dict[str, Any]] = []
    total = 0.0
    for row in closed:
        when = _parse_time(row.get("closed_at"))
        if cutoff and (when is None or when < cutoff):
            continue
        pnl = float(row.get("pnl_sol") or 0.0)
        total += pnl
        kept.append(
            {
                "id": row.get("id"),
                "name": row.get("name"),
                "symbol": row.get("symbol"),
                "mint": row.get("mint"),
                "pnl_sol": pnl,
                "pnl_pct": row.get("pnl_pct"),
                "exit_reason": row.get("exit_reason"),
                "closed_at": _iso(row.get("closed_at")),
            }
        )

    open_view = []
    for pos in opened:
        round_row = open_rounds.get(int(pos["round_id"])) if pos.get("round_id") else None
        open_view.append(
            {
                "mint": pos.get("mint"),
                "name": pos.get("name"),
                "symbol": pos.get("symbol"),
                "cost_sol": pos.get("cost_sol"),
                "bought_sol": pos.get("bought_sol"),
                "tokens": pos.get("tokens"),
                "opened_at": _iso(pos.get("opened_at")),
                "tp": round_row.get("tp") if round_row else None,
                "sl": round_row.get("sl") if round_row else None,
            }
        )

    return {
        "ok": True,
        "missing_ledger": False,
        "cash_sol": cash,
        "window": window,
        "closed_pnl_sol": total,
        "closed_count": len(kept),
        "closed": kept,
        "open": open_view,
    }
