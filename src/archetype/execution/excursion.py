"""
peak gain + max drawdown for the coin we are holding.

both are the spot price vs our entry spot (same basis as tp/sl), watched on every
tick while a round is open. peak_gain_pct is the best the move ever got (>= 0),
max_drawdown_pct is the worst (<= 0). stored on the round row, settled at close.

the live socket calls observe() for every tick of every coin, so that stays cheap:
one dict lookup unless we actually hold the coin.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from archetype.execution.ledger import ensure_trade_ledger

log = logging.getLogger("archetype.excursion")

# how often a new extreme gets written to the round row (crash safety only)
_FLUSH_SEC = 5.0


@dataclass
class Excursion:
    """running extremes for one open round."""

    ledger_path: Path
    round_id: int
    entry_spot: float
    peak: float = 0.0
    trough: float = 0.0
    last_flush: float = 0.0
    dirty: bool = False

    def note(self, price_sol: float) -> bool:
        """fold one spot price in. true when a new extreme was set."""
        if self.entry_spot <= 0 or price_sol <= 0:
            return False
        move = (price_sol / self.entry_spot - 1.0) * 100.0
        changed = False
        if move > self.peak:
            self.peak = move
            changed = True
        if move < self.trough:
            self.trough = move
            changed = True
        if changed:
            self.dirty = True
        return changed


_ACTIVE: dict[str, Excursion] = {}
_LOCK = threading.Lock()


def _read_saved(ledger_path: Path, round_id: int) -> tuple[float, float]:
    """peak / trough already on the round row (0, 0 if none). survives a restart."""
    ensure_trade_ledger(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        row = conn.execute(
            "SELECT peak_gain_pct, max_drawdown_pct FROM trade_rounds WHERE id = ?",
            (int(round_id),),
        ).fetchone()
    if row is None:
        return 0.0, 0.0
    peak = float(row[0]) if row[0] is not None else 0.0
    trough = float(row[1]) if row[1] is not None else 0.0
    return max(0.0, peak), min(0.0, trough)


def write_excursion(
    ledger_path: Path, round_id: int, peak: float, trough: float
) -> None:
    """put the extremes on the round row."""
    ensure_trade_ledger(ledger_path)
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            "UPDATE trade_rounds SET peak_gain_pct = ?, max_drawdown_pct = ? "
            "WHERE id = ?",
            (float(peak), float(trough), int(round_id)),
        )
        conn.commit()


def start_tracking(
    ledger_path: Path, mint: str, round_id: int, entry_spot: float
) -> None:
    """
    start (or update) tracking for a held coin.

    a second buy in the same round only moves the entry spot, the extremes stay.
    after a restart the saved extremes on the round row are picked back up.
    """
    mint = mint.strip()
    with _LOCK:
        cur = _ACTIVE.get(mint)
        if cur is not None and cur.round_id == int(round_id):
            cur.entry_spot = float(entry_spot)
            return
    peak, trough = _read_saved(ledger_path, round_id)
    with _LOCK:
        _ACTIVE[mint] = Excursion(
            ledger_path=ledger_path,
            round_id=int(round_id),
            entry_spot=float(entry_spot),
            peak=peak,
            trough=trough,
        )


def is_tracking(mint: str) -> bool:
    """true while we hold extremes in memory for this coin."""
    with _LOCK:
        return mint.strip() in _ACTIVE


def observe(mint: str, price_sol: float) -> None:
    """
    called by the live socket for every tick. no-op unless we hold the coin.

    new extremes are flushed to the round row at most every few seconds, on a worker
    thread so the event loop never waits on sqlite.
    """
    ex = _ACTIVE.get(mint)
    if ex is None:
        return
    with _LOCK:
        ex.note(price_sol)
        now = time.monotonic()
        if not ex.dirty or now - ex.last_flush < _FLUSH_SEC:
            return
        ex.dirty = False
        ex.last_flush = now
        args = (ex.ledger_path, ex.round_id, ex.peak, ex.trough)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _safe_write(*args)
        return
    loop.run_in_executor(None, _safe_write, *args)


def _safe_write(
    ledger_path: Path, round_id: int, peak: float, trough: float
) -> None:
    """flush that never raises (a missed flush only matters on a crash)."""
    try:
        write_excursion(ledger_path, round_id, peak, trough)
    except Exception as exc:  # noqa: BLE001
        log.info("excursion flush failed round=%s: %s", round_id, exc)


def settle(
    ledger_path: Path,
    mint: str,
    round_id: int,
    entry_spot: float,
    exit_spot: float | None,
) -> tuple[float, float]:
    """
    final extremes for a round that is closing. also writes them and stops tracking.

    the closing tick counts too. if nothing was tracking (restart, cli buy), falls
    back to whatever is on the row plus the closing tick.
    """
    mint = mint.strip()
    with _LOCK:
        ex = _ACTIVE.pop(mint, None)
    if ex is not None and ex.round_id == int(round_id):
        ex.entry_spot = float(entry_spot) or ex.entry_spot
    else:
        peak, trough = _read_saved(ledger_path, round_id)
        ex = Excursion(
            ledger_path=ledger_path,
            round_id=int(round_id),
            entry_spot=float(entry_spot),
            peak=peak,
            trough=trough,
        )
    if exit_spot is not None:
        ex.note(exit_spot)
    write_excursion(ledger_path, round_id, ex.peak, ex.trough)
    return ex.peak, ex.trough


def forget(mint: str) -> None:
    """drop in-memory tracking (tests)."""
    with _LOCK:
        _ACTIVE.pop(mint.strip(), None)
