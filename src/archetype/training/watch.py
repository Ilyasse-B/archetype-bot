"""
post-trade, post-reject, and post-timeout watches.

one shared helius websocket. each coin keeps its own timer.
the model is not called. a watch failure does not stop the agent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import websockets

from archetype.agent.store import insert_watch, open_watches, update_watch
from archetype.filters.helius import HeliusRpc
from archetype.filters.sol_price import get_sol_usd
from archetype.filters.thresholds import WSOL_MINT
from archetype.price.convert import quote_ui_to_sol, signed_quote_ui_to_sol, virtual_quote_ui
from archetype.price.models import PriceTick, build_tick
from archetype.price.resolve import resolve_pool
from archetype.price.snapshot import fetch_price_tick
from archetype.price.stream import _parse_pool_virtual_quote, _parse_token_notification
from archetype.training.session import attach_post_outcome, write_watch_file

log = logging.getLogger("archetype.training.watch")

WATCH_SEC = 15 * 60
FLOOR_RATIO = 0.50


@dataclass
class _CoinBooks:
    """reserves for one watched mint, same idea as the per-coin price socket."""

    mint: str
    pool: str
    base_ata: str
    quote_ata: str
    quote_mint: str
    quote_dec: int
    supply_ui: float
    decimals: int
    is_pump: bool
    name: str | None = None
    symbol: str | None = None
    base_ui: float = 0.0
    quote_ui: float = 0.0
    vq_ui: float = 0.0
    base_fresh: bool = False
    quote_fresh: bool = False
    sub_ids: dict[int, str] = field(default_factory=dict)
    pending: dict[int, str] = field(default_factory=dict)


@dataclass
class OpenWatch:
    """one coin still being watched after the agent left it."""

    id: int
    session_id: str
    mint: str
    kind: str
    started_at: float
    deadline_at: float
    entry_mcap_usd: float | None
    peak_mcap_usd: float | None
    trough_mcap_usd: float | None
    end_mcap_usd: float | None
    migration_price_sol: float | None
    floor_price_sol: float | None
    last_price_sol: float | None = None
    books: _CoinBooks | None = None
    pool_hint: str | None = None
    name: str | None = None
    symbol: str | None = None


class SharedWatchSocket:
    """
    one websocket for every post-watch.

    subscribe when a watch starts, unsubscribe when it ends.
    tests can pass their own connect() so this never hits the network.
    """

    def __init__(
        self,
        ws_url: str,
        *,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self._connect = connect or websockets.connect
        self._ws: Any = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._req = 0
        self._books: dict[str, _CoinBooks] = {}
        self._sub_mint: dict[int, str] = {}
        self._pending: dict[int, tuple[str, str]] = {}
        self.on_tick: Callable[[PriceTick], Any] | None = None
        self.rpc: HeliusRpc | None = None
        self.subscribed: set[str] = set()

    async def start(self) -> None:
        """open the socket loop if it is not already running."""
        if self._task is not None and not self._task.done():
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="watch-socket")

    async def stop(self) -> None:
        """close the shared socket."""
        self._stop.set()
        task = self._task
        self._task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._ws = None
        self.subscribed.clear()

    async def subscribe(self, books: _CoinBooks) -> None:
        """add this coin's vaults, and the pool account if it is pumpswap."""
        async with self._lock:
            self._books[books.mint] = books
            self.subscribed.add(books.mint)
            ws = self._ws
        if ws is None:
            return
        await self._send_subs(ws, books)

    async def unsubscribe(self, mint: str) -> None:
        """drop this coin. the socket stays up for the others."""
        mint = mint.strip()
        async with self._lock:
            books = self._books.pop(mint, None)
            self.subscribed.discard(mint)
            ws = self._ws
        if books is None or ws is None:
            return
        for sub_id in list(books.sub_ids):
            try:
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": self._next_id(),
                            "method": "accountUnsubscribe",
                            "params": [sub_id],
                        }
                    )
                )
            except Exception:  # noqa: BLE001
                log.info("watch unsubscribe failed %s", mint, exc_info=True)
            self._sub_mint.pop(sub_id, None)

    def watching(self, mint: str) -> bool:
        """true while this mint is subscribed on the shared socket."""
        return mint.strip() in self.subscribed

    def _next_id(self) -> int:
        self._req += 1
        return self._req

    async def _run(self) -> None:
        """keep one connection up and resubscribe after a drop."""
        while not self._stop.is_set():
            try:
                async with self._connect(
                    self.ws_url, ping_interval=20, ping_timeout=20
                ) as ws:
                    self._ws = ws
                    async with self._lock:
                        books = list(self._books.values())
                    for book in books:
                        await self._send_subs(ws, book)
                    while not self._stop.is_set():
                        raw = await ws.recv()
                        await self._on_message(raw)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                if self._stop.is_set():
                    return
                log.info("watch socket dropped, reconnecting", exc_info=True)
                await asyncio.sleep(1.0)
            finally:
                self._ws = None

    async def _send_subs(self, ws: Any, books: _CoinBooks) -> None:
        """accountSubscribe for base, quote, and maybe the pool."""
        books.sub_ids.clear()
        books.pending.clear()
        subs = [("base", books.base_ata, "jsonParsed"), ("quote", books.quote_ata, "jsonParsed")]
        if books.is_pump:
            subs.append(("pool", books.pool, "base64"))
        for kind, account, enc in subs:
            mid = self._next_id()
            books.pending[mid] = kind
            self._pending[mid] = (books.mint, kind)
            await ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "method": "accountSubscribe",
                        "params": [
                            account,
                            {"encoding": enc, "commitment": "confirmed"},
                        ],
                    }
                )
            )

    async def _on_message(self, raw: Any) -> None:
        """route one websocket frame to the coin that owns the subscription."""
        try:
            msg = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if "result" in msg and "id" in msg and "method" not in msg:
            pending = self._pending.pop(int(msg["id"]), None)
            if pending is None:
                return
            mint, kind = pending
            books = self._books.get(mint)
            if books is None:
                return
            sub_id = int(msg["result"])
            books.sub_ids[sub_id] = kind
            books.pending.pop(int(msg["id"]), None)
            self._sub_mint[sub_id] = mint
            return
        if msg.get("method") != "accountNotification":
            return
        params = msg.get("params") or {}
        sub_id = params.get("subscription")
        if sub_id is None:
            return
        mint = self._sub_mint.get(int(sub_id))
        books = self._books.get(mint or "")
        if books is None:
            return
        kind = books.sub_ids.get(int(sub_id))
        result = params.get("result") or {}
        value = result.get("value") or {}
        slot = (result.get("context") or {}).get("slot")
        if kind == "pool":
            raw_vq = _parse_pool_virtual_quote(value)
            if raw_vq is not None:
                books.vq_ui = virtual_quote_ui(raw_vq, {"decimals": books.quote_dec})
            return
        amount_ui, amount_raw, decimals = _parse_token_notification(value)
        if kind == "base" and amount_ui is not None:
            books.base_ui = float(amount_ui)
            books.base_fresh = True
        elif kind == "quote":
            if amount_ui is not None:
                books.quote_ui = float(amount_ui)
                books.quote_fresh = True
            elif amount_raw is not None and decimals is not None:
                books.quote_ui = int(amount_raw) / (10 ** int(decimals))
                books.quote_fresh = True
        if not (books.base_fresh and books.quote_fresh):
            return
        books.base_fresh = False
        books.quote_fresh = False
        tick = self._tick_from_books(books, slot)
        if tick is None or self.on_tick is None:
            return
        maybe = self.on_tick(tick)
        if asyncio.iscoroutine(maybe):
            await maybe

    def _tick_from_books(self, books: _CoinBooks, slot: Any) -> PriceTick | None:
        """same price maths as the focused coin socket."""
        if self.rpc is None:
            return None
        try:
            sol_usd = get_sol_usd(self.rpc)
            quote_sol = quote_ui_to_sol(self.rpc, books.quote_mint, books.quote_ui)
            vq_sol = (
                signed_quote_ui_to_sol(self.rpc, books.quote_mint, books.vq_ui)
                if books.vq_ui
                else 0.0
            )
            return build_tick(
                mint=books.mint,
                pool=books.pool,
                base_ui=books.base_ui,
                quote_sol=quote_sol,
                supply_ui=books.supply_ui,
                decimals=books.decimals,
                sol_usd=sol_usd,
                name=books.name,
                symbol=books.symbol,
                slot=int(slot) if slot is not None else None,
                source="ws",
                quote_mint=books.quote_mint,
                pool_quote_ui=books.quote_ui,
                virtual_quote_ui=books.vq_ui,
                virtual_quote_sol=vq_sol,
                quote_decimals=books.quote_dec,
            )
        except Exception:  # noqa: BLE001
            log.info("watch tick failed %s", books.mint, exc_info=True)
            return None


class WatchSupervisor:
    """holds every open post-watch. one timer each."""

    def __init__(
        self,
        rpc: HeliusRpc | None,
        ledger_path: Path,
        data_dir: Path,
        *,
        live: Any = None,
        watch_sec: float = WATCH_SEC,
        floor_ratio: float = FLOOR_RATIO,
        socket: SharedWatchSocket | None = None,
        resolve: bool = True,
    ) -> None:
        self.rpc = rpc
        self.ledger_path = Path(ledger_path)
        self.data_dir = Path(data_dir)
        self.live = live
        self.watch_sec = float(watch_sec)
        self.floor_ratio = float(floor_ratio)
        self.resolve = resolve
        self.socket = socket
        if self.socket is None and rpc is not None and rpc.enabled:
            self.socket = SharedWatchSocket(rpc.ws_url)
            self.socket.rpc = rpc
        if self.socket is not None:
            self.socket.on_tick = self._on_tick
            self.socket.rpc = rpc
        self._open: dict[str, OpenWatch] = {}
        self._timer: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """reload open watches and start the shared socket."""
        if self.socket is not None:
            await self.socket.start()
        await self.reload()
        if self._timer is None or self._timer.done():
            self._timer = asyncio.create_task(self._deadlines(), name="watch-deadlines")

    async def stop(self) -> None:
        """daemon is going down. keep the peak seen so far."""
        if self._timer is not None:
            self._timer.cancel()
            try:
                await self._timer
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._timer = None
        for session_id in list(self._open):
            await self._finish(session_id, "daemon_stop")
        if self.socket is not None:
            await self.socket.stop()

    async def reload(self) -> None:
        """continue watches that were still open, until their original deadline."""
        try:
            rows = open_watches(self.ledger_path)
        except Exception:  # noqa: BLE001
            log.warning("open watches not reloaded", exc_info=True)
            return
        now = time.time()
        for row in rows:
            session_id = str(row.get("session_id") or "")
            if not session_id or session_id in self._open:
                continue
            watch = OpenWatch(
                id=int(row["id"]),
                session_id=session_id,
                mint=str(row.get("mint") or ""),
                kind=str(row.get("kind") or ""),
                started_at=float(row.get("started_at") or now),
                deadline_at=float(row.get("deadline_at") or now),
                entry_mcap_usd=_num(row.get("entry_mcap_usd")),
                peak_mcap_usd=_num(row.get("peak_mcap_usd")),
                trough_mcap_usd=_num(row.get("trough_mcap_usd"))
                or _num(row.get("entry_mcap_usd")),
                end_mcap_usd=_num(row.get("end_mcap_usd")),
                migration_price_sol=_num(row.get("migration_price_sol")),
                floor_price_sol=_num(row.get("floor_price_sol")),
            )
            self._open[session_id] = watch
            if watch.deadline_at <= now:
                await self._finish(session_id, "time")
                continue
            await self._arm(watch)

    async def begin(self, spec: dict[str, Any]) -> None:
        """start one watch after the agent has left the coin."""
        session_id = str(spec.get("session_id") or "").strip()
        mint = str(spec.get("mint") or "").strip()
        if not session_id or not mint:
            return
        if session_id in self._open:
            return
        now = time.time()
        migration = _num(spec.get("migration_price_sol"))
        floor = (self.floor_ratio * migration) if migration else None
        entry = _num(spec.get("entry_mcap_usd"))
        peak = _num(spec.get("peak_mcap_usd")) or entry
        # trough starts at entry, or lower if the bag already saw a drawdown
        trough = _num(spec.get("trough_mcap_usd")) or entry
        row = {
            "session_id": session_id,
            "mint": mint,
            "kind": spec.get("kind"),
            "round_id": spec.get("round_id"),
            "reject_id": spec.get("reject_id"),
            "migration_price_sol": migration,
            "floor_price_sol": floor,
            "started_at": now,
            "deadline_at": now + self.watch_sec,
            "entry_mcap_usd": entry,
            "peak_mcap_usd": peak,
            "peak_profit_pct": _profit(peak, entry),
            "trough_mcap_usd": trough,
            "trough_profit_pct": _profit(trough, entry),
            "end_mcap_usd": entry,
            "price_source": "live",
            "status": "open",
        }
        try:
            watch_id = insert_watch(self.ledger_path, row)
        except Exception:  # noqa: BLE001
            log.warning("watch row not stored %s", session_id, exc_info=True)
            return
        watch = OpenWatch(
            id=watch_id,
            session_id=session_id,
            mint=mint,
            kind=str(spec.get("kind") or ""),
            started_at=now,
            deadline_at=now + self.watch_sec,
            entry_mcap_usd=entry,
            peak_mcap_usd=peak,
            trough_mcap_usd=trough,
            end_mcap_usd=entry,
            migration_price_sol=migration,
            floor_price_sol=floor,
            pool_hint=spec.get("pool"),
            name=spec.get("name"),
            symbol=spec.get("symbol"),
        )
        self._open[session_id] = watch
        log.info("WATCH START %s %s %s", watch.kind, mint, session_id)
        await self._arm(watch)

    def note_price(
        self,
        mint: str,
        *,
        price_sol: float | None,
        fdv_usd: float | None,
    ) -> None:
        """one live price for this mint. used by the socket and by tests."""
        mint = mint.strip()
        for watch in list(self._open.values()):
            if watch.mint != mint:
                continue
            if isinstance(fdv_usd, (int, float)) and fdv_usd > 0:
                watch.end_mcap_usd = float(fdv_usd)
                if watch.peak_mcap_usd is None or float(fdv_usd) > watch.peak_mcap_usd:
                    watch.peak_mcap_usd = float(fdv_usd)
                if watch.trough_mcap_usd is None or float(fdv_usd) < watch.trough_mcap_usd:
                    watch.trough_mcap_usd = float(fdv_usd)
            if isinstance(price_sol, (int, float)) and price_sol > 0:
                watch.last_price_sol = float(price_sol)
            self._persist_peak(watch)

    async def _on_tick(self, tick: PriceTick) -> None:
        """shared socket delivered a price."""
        self.note_price(tick.mint, price_sol=tick.price_sol, fdv_usd=tick.fdv_usd)

    async def _arm(self, watch: OpenWatch) -> None:
        """take a price source for this coin."""
        live = self.live
        if live is not None and getattr(live, "watching", lambda _m: False)(watch.mint):
            tick = live.latest(watch.mint)
            if tick is not None:
                self.note_price(
                    watch.mint, price_sol=tick.price_sol, fdv_usd=tick.fdv_usd
                )

            async def _from_focus(got: PriceTick, mint: str = watch.mint) -> None:
                self.note_price(mint, price_sol=got.price_sol, fdv_usd=got.fdv_usd)

            live.add_listener(watch.mint, _from_focus)
            watch.books = None
            return
        if not self.resolve or self.rpc is None or not self.rpc.enabled:
            return
        try:
            resolved = await asyncio.to_thread(
                resolve_pool,
                self.rpc,
                watch.mint,
                known_pool=watch.pool_hint,
                name=watch.name,
                symbol=watch.symbol,
                ledger_path=self.ledger_path,
            )
            tick0 = await asyncio.to_thread(
                fetch_price_tick,
                self.rpc,
                watch.mint,
                resolved=resolved,
                name=watch.name or resolved.name,
                symbol=watch.symbol or resolved.symbol,
                ledger_path=self.ledger_path,
            )
            self.note_price(
                watch.mint, price_sol=tick0.price_sol, fdv_usd=tick0.fdv_usd
            )
            pool = resolved.pool
            books = _CoinBooks(
                mint=watch.mint,
                pool=pool.address,
                base_ata=pool.pool_base_token_account,
                quote_ata=pool.pool_quote_token_account,
                quote_mint=pool.quote_mint or WSOL_MINT,
                quote_dec=int(tick0.quote_decimals or 9),
                supply_ui=resolved.supply_ui,
                decimals=resolved.decimals,
                is_pump=bool(pool.is_pump_amm),
                name=watch.name or resolved.name,
                symbol=watch.symbol or resolved.symbol,
                base_ui=float(tick0.pool_base_ui),
                quote_ui=float(tick0.pool_quote_ui or 0.0),
                vq_ui=float(tick0.virtual_quote_ui or 0.0),
            )
            watch.books = books
            if self.socket is not None:
                await self.socket.subscribe(books)
        except Exception:  # noqa: BLE001
            log.info("watch price not armed %s", watch.mint, exc_info=True)

    async def pump(self) -> None:
        """check every open watch once. tests use this instead of waiting on the timer."""
        now = time.time()
        for session_id, watch in list(self._open.items()):
            if now >= watch.deadline_at:
                await self._finish(session_id, "time")
            elif self._is_dead(watch):
                await self._finish(session_id, "dead")

    async def _deadlines(self) -> None:
        """each watch ends on its own clock."""
        while True:
            now = time.time()
            for session_id, watch in list(self._open.items()):
                if now >= watch.deadline_at:
                    await self._finish(session_id, "time")
                elif self._is_dead(watch):
                    await self._finish(session_id, "dead")
            await asyncio.sleep(0.25)

    def _is_dead(self, watch: OpenWatch) -> bool:
        """live price at or under 0.50 times this coin's migration price."""
        if watch.floor_price_sol is None or watch.last_price_sol is None:
            return False
        return watch.last_price_sol <= watch.floor_price_sol

    def _persist_peak(self, watch: OpenWatch) -> None:
        # keeps the live high and low on the row while the watch is still open
        try:
            update_watch(
                self.ledger_path,
                watch.id,
                peak_mcap_usd=watch.peak_mcap_usd,
                peak_profit_pct=_profit(watch.peak_mcap_usd, watch.entry_mcap_usd),
                trough_mcap_usd=watch.trough_mcap_usd,
                trough_profit_pct=_profit(watch.trough_mcap_usd, watch.entry_mcap_usd),
                end_mcap_usd=watch.end_mcap_usd,
            )
        except Exception:  # noqa: BLE001
            log.info("watch peak not stored %s", watch.session_id, exc_info=True)

    async def _finish(self, session_id: str, reason: str) -> None:
        """close one watch and write the files."""
        async with self._lock:
            watch = self._open.pop(session_id, None)
        if watch is None:
            return
        ended = time.time()
        profit = _profit(watch.peak_mcap_usd, watch.entry_mcap_usd)
        trough_pct = _profit(watch.trough_mcap_usd, watch.entry_mcap_usd)
        try:
            update_watch(
                self.ledger_path,
                watch.id,
                ended_at=ended,
                peak_mcap_usd=watch.peak_mcap_usd,
                peak_profit_pct=profit,
                trough_mcap_usd=watch.trough_mcap_usd,
                trough_profit_pct=trough_pct,
                end_mcap_usd=watch.end_mcap_usd,
                end_reason=reason,
                status="done",
            )
        except Exception:  # noqa: BLE001
            log.warning("watch close not stored %s", session_id, exc_info=True)
        payload = {
            "session_id": session_id,
            "mint": watch.mint,
            "kind": watch.kind,
            "started_at": watch.started_at,
            "deadline_at": watch.deadline_at,
            "ended_at": ended,
            "entry_mcap_usd": watch.entry_mcap_usd,
            "peak_mcap_usd": watch.peak_mcap_usd,
            "peak_profit_pct": profit,
            "trough_mcap_usd": watch.trough_mcap_usd,
            "trough_profit_pct": trough_pct,
            "end_mcap_usd": watch.end_mcap_usd,
            "end_reason": reason,
            "price_source": "live",
            "status": "done",
            "migration_price_sol": watch.migration_price_sol,
            "floor_price_sol": watch.floor_price_sol,
        }
        write_watch_file(self.data_dir, session_id, payload)
        attach_post_outcome(self.data_dir, session_id, payload)
        if self.socket is not None and self.socket.watching(watch.mint):
            # another watch on the same mint would be odd. still only drop if this was the last.
            still = any(item.mint == watch.mint for item in self._open.values())
            if not still:
                await self.socket.unsubscribe(watch.mint)
        log.info("WATCH END %s %s %s", watch.mint, session_id, reason)


def _num(val: Any) -> float | None:
    """positive float or None."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _profit(level: float | None, entry: float | None) -> float | None:
    """move from the entry mark to a high or low, in percent. troughs come out negative."""
    if level is None or entry is None or entry <= 0:
        return None
    return (level / entry - 1.0) * 100.0
