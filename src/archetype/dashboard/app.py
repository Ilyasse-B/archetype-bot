"""
dashboard web app on localhost.

does not start or stop the daemon. live pages proxy the daemon when it is up.
history and portfolio read local files.
"""

from __future__ import annotations

import asyncio
import webbrowser
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from archetype.config import REPO_ROOT, get_settings
from archetype.dashboard import DASHBOARD_HOST, DASHBOARD_PORT
from archetype.dashboard.device import device_snapshot
from archetype.dashboard.store import focus_card, history_detail, history_list, portfolio
from archetype.llm.transcript import TRANSCRIPTS_DIR
from archetype.process import already_running, pidfile_path

_PAGE = REPO_ROOT / "web" / "dashboard" / "index.html"


def _loopback(host: str) -> bool:
    """true for a browser on this machine."""
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


async def _daemon_json(base: str, path: str, timeout: float = 3.0) -> dict[str, Any] | None:
    """get json from the local daemon. none if it is down."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{base.rstrip('/')}{path}")
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _daemon_post(
    base: str,
    path: str,
    body: dict[str, Any],
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    """post json to the local daemon. none if it is down or refuses."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{base.rstrip('/')}{path}", json=body)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def create_dashboard_app() -> FastAPI:
    """build the dashboard. callers should bind it to localhost."""
    app = FastAPI(title="Archetype dashboard", docs_url=None, redoc_url=None)
    settings = get_settings()

    @app.middleware("http")
    async def localhost_only(request: Request, call_next):  # type: ignore[no-untyped-def]
        host = (request.client.host if request.client else "") or ""
        if not _loopback(host):
            return HTMLResponse("localhost only", status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if not _PAGE.is_file():
            raise HTTPException(500, "web/dashboard/index.html missing")
        return HTMLResponse(_PAGE.read_text(encoding="utf-8"))

    @app.get("/api/history")
    async def api_history() -> dict[str, Any]:
        return await asyncio.to_thread(history_list, settings.resolved_trading_ledger_db())

    @app.get("/api/history/{item_id}")
    async def api_history_detail(item_id: str) -> dict[str, Any]:
        detail = await asyncio.to_thread(
            history_detail,
            settings.resolved_trading_ledger_db(),
            settings.data_dir,
            TRANSCRIPTS_DIR,
            item_id,
        )
        if detail is None:
            raise HTTPException(404, "no passed coin with that id")
        return detail

    @app.get("/api/portfolio")
    async def api_portfolio(window: str = Query("all")) -> dict[str, Any]:
        data = await asyncio.to_thread(
            portfolio,
            settings.resolved_trading_ledger_db(),
            window,
        )
        # live marks only if the daemon is already up. dont start it.
        marks = await _daemon_json(settings.base_url, "/paper/balance", timeout=8.0)
        data["marks_available"] = bool(marks and marks.get("ok"))
        if data["marks_available"] and marks is not None:
            by_mint = {
                str(pos.get("mint")): pos
                for pos in (marks.get("positions") or [])
                if isinstance(pos, dict)
            }
            for pos in data.get("open") or []:
                mark = by_mint.get(str(pos.get("mint")))
                if not mark:
                    continue
                pos["value_sol"] = mark.get("value_sol")
                pos["pnl_sol"] = mark.get("pnl_sol")
                pos["pnl_pct"] = mark.get("pnl_pct")
        return data

    @app.get("/api/device")
    async def api_device() -> dict[str, Any]:
        pid = already_running(pidfile_path(settings.data_dir))
        snap = await asyncio.to_thread(device_snapshot, pid)
        health = await _daemon_json(settings.base_url, "/health")
        snap["daemon_up"] = bool(health and health.get("ok"))
        snap["daemon_pid"] = pid
        return snap

    @app.get("/api/live/status")
    async def api_live_status() -> dict[str, Any]:
        health = await _daemon_json(settings.base_url, "/health")
        if not health:
            return {
                "ok": True,
                "daemon_up": False,
                "agent_running": False,
                "message": "daemon is down",
            }
        status = await _daemon_json(settings.base_url, "/status") or {}
        loop = await _daemon_json(settings.base_url, "/agent/loop") or {}
        mint = loop.get("mint")
        # the loop status has the mint. name and symbol live on the stored pass.
        card = {}
        peek = None
        if mint:
            card = await asyncio.to_thread(
                focus_card, settings.resolved_trading_ledger_db(), str(mint)
            )
            # live vault mcap, and the bag mark once we hold the coin
            peek = await _daemon_post(
                settings.base_url,
                "/agent/peek",
                {"mint": str(mint)},
                timeout=8.0,
            )
        holding = bool(peek and peek.get("holding"))
        return {
            "ok": True,
            "daemon_up": True,
            "agent_running": bool(loop.get("running")),
            "phase": loop.get("phase") or status.get("agent_state"),
            "mint": mint,
            "name": card.get("name") or (peek or {}).get("name") or loop.get("name"),
            "symbol": card.get("symbol") or (peek or {}).get("symbol") or loop.get("symbol"),
            "last_action": loop.get("last_action"),
            "last_narrative": loop.get("last_narrative"),
            "llm_mode": loop.get("llm_mode") or status.get("llm_mode"),
            "migrations_received": status.get("migrations_received"),
            "mcap_usd": (peek or {}).get("fdv_usd"),
            "holding": holding,
            "position_sol": (peek or {}).get("value_sol") if holding else None,
            "position_pnl_sol": (peek or {}).get("pnl_sol") if holding else None,
            # same mark as the SOL pnl. peek already has the percent.
            "position_pnl_pct": (peek or {}).get("pnl_pct") if holding else None,
            "message": status.get("message") or "daemon up",
        }

    @app.get("/api/live/events")
    async def api_live_events(after_id: int = Query(0, ge=0)) -> dict[str, Any]:
        """recent agent lines, so a refresh can catch the current coin."""
        data = await _daemon_json(
            settings.base_url,
            f"/agent/events?after_id={after_id}&limit=100",
        )
        if data is None:
            return {"ok": True, "running": False, "events": [], "daemon_up": False}
        data["daemon_up"] = True
        return data

    @app.get("/api/live")
    async def api_live() -> StreamingResponse:
        health = await _daemon_json(settings.base_url, "/health")
        if not health:
            raise HTTPException(503, "daemon is down")

        async def _gen() -> AsyncIterator[bytes]:
            url = f"{settings.base_url.rstrip('/')}/live"
            try:
                async with httpx.AsyncClient(timeout=None) as client:
                    async with client.stream("GET", url) as resp:
                        if resp.status_code != 200:
                            yield b'data: {"stream":"error","message":"daemon live feed failed"}\n\n'
                            return
                        async for chunk in resp.aiter_bytes():
                            yield chunk
            except httpx.HTTPError:
                yield b'data: {"stream":"error","message":"daemon live feed closed"}\n\n'

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/health")
    async def api_health() -> JSONResponse:
        return JSONResponse({"ok": True})

    return app


def run(
    host: str = DASHBOARD_HOST,
    port: int = DASHBOARD_PORT,
    open_browser: bool = True,
) -> None:
    """serve the dashboard until ctrl+c."""
    import uvicorn

    if host not in ("127.0.0.1", "localhost"):
        raise SystemExit("dashboard binds to localhost only")
    url = f"http://{host}:{port}/"
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(create_dashboard_app(), host=host, port=port, log_level="warning")
