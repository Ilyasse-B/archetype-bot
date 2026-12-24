"""
cli client — talks to the daemon over localhost fastapi.

keeps interactive stuff out of the agent process.
"""

from __future__ import annotations

import json
import time
from datetime import datetime

import httpx
import typer
from rich.console import Console
from rich.table import Table

from archetype import __version__
from archetype.config import get_settings
from archetype.process import pidfile_path, stop_daemon

app = typer.Typer(
    name="archetype",
    help="Archetype memecoin agent CLI (talks to local daemon).",
    add_completion=False,
    no_args_is_help=True,
)
console = Console()


def _client() -> tuple[httpx.Client, str]:
    """httpx client pointed at local daemon."""
    settings = get_settings()
    return httpx.Client(base_url=settings.base_url, timeout=10.0), settings.base_url


def _get(path: str, timeout: float = 5.0) -> httpx.Response:
    """GET against the local daemon; exit nicely if its down."""
    settings = get_settings()
    url = f"{settings.base_url}{path}"
    try:
        return httpx.get(url, timeout=timeout)
    except httpx.ConnectError:
        console.print(
            f"[red]daemon not reachable at {settings.base_url}[/red]\n"
            "start it with: [bold]uv run python -m archetype.daemon[/bold]"
        )
        raise typer.Exit(code=1) from None
    except httpx.HTTPError as exc:
        console.print(f"[red]request failed:[/red] {exc}")
        raise typer.Exit(code=1) from None


def _post(path: str, json: dict | None = None, timeout: float = 60.0) -> httpx.Response:
    """POST against the local daemon; exit nicely if its down."""
    settings = get_settings()
    url = f"{settings.base_url}{path}"
    try:
        return httpx.post(url, json=json or {}, timeout=timeout)
    except httpx.ConnectError:
        console.print(
            f"[red]daemon not reachable at {settings.base_url}[/red]\n"
            "start it with: [bold]uv run python -m archetype.daemon[/bold]"
        )
        raise typer.Exit(code=1) from None
    except httpx.HTTPError as exc:
        console.print(f"[red]request failed:[/red] {exc}")
        raise typer.Exit(code=1) from None


def _api_error(resp: httpx.Response, label: str) -> None:
    """print fastapi error detail and exit."""
    detail = ""
    try:
        detail = str(resp.json().get("detail") or resp.text)
    except Exception:  # noqa: BLE001
        detail = resp.text
    console.print(f"[red]{label}:[/red] {detail}")
    raise typer.Exit(code=1)


def _position_from_api(data: dict | None):
    """rebuild Position from daemon JSON (for local watch PnL)."""
    if not data:
        return None
    from archetype.execution.wallet import Position

    return Position(
        id=int(data.get("id") or 0),
        mint=str(data["mint"]),
        name=data.get("name"),
        symbol=data.get("symbol"),
        tokens=float(data["tokens"]),
        cost_sol=float(data["cost_sol"]),
        entry_price_sol=float(data["entry_price_sol"]),
        entry_fdv_usd=(
            float(data["entry_fdv_usd"])
            if data.get("entry_fdv_usd") is not None
            else None
        ),
        opened_at=str(data.get("opened_at") or ""),
        initial_cost_sol=float(data.get("initial_cost_sol") or 0),
        pool=data.get("pool"),
        bought_sol=float(data.get("bought_sol") or data.get("cost_sol") or 0),
        sold_sol=float(data.get("sold_sol") or 0),
        round_id=(
            int(data["round_id"]) if data.get("round_id") is not None else None
        ),
        profit_pct=(
            float(data["profit_pct"])
            if data.get("profit_pct") is not None
            else None
        ),
        loss_pct=(
            float(data["loss_pct"]) if data.get("loss_pct") is not None else None
        ),
    )


def _print_migration_rows(migrations: list[dict], show_filter: bool = False) -> None:
    """pretty table for migration events."""
    if not migrations:
        console.print("[dim]no migrations in buffer yet[/dim]")
        return
    table = Table(title="Recent migrations")
    table.add_column("#", style="cyan")
    table.add_column("received")
    table.add_column("filter")
    table.add_column("name")
    table.add_column("socials")
    table.add_column("mcap$")
    table.add_column("feesSOL")
    table.add_column("mint")
    table.add_column("reasons")
    for m in migrations:
        received = m.get("received_at") or ""
        if isinstance(received, str) and "T" in received:
            received = received.replace("T", " ")[:19]
        passed = m.get("filter_passed")
        filt = "PASS" if passed is True else ("FAIL" if passed is False else "…")
        metrics = m.get("filter_metrics") or {}
        meta = m.get("metadata") or metrics.get("metadata") or {}
        name = (m.get("name") or meta.get("name") or "")[:20]
        socials = ",".join(meta.get("socials_present") or metrics.get("socials_present") or [])
        mcap = metrics.get("market_cap_usd")
        fees = metrics.get("estimated_global_fees_sol")
        mcap_s = f"{mcap:,.0f}" if isinstance(mcap, (int, float)) else ""
        fees_s = f"{fees:.2f}" if isinstance(fees, (int, float)) else ""
        reasons = "; ".join(m.get("filter_reasons") or [])[:60]
        table.add_row(
            str(m.get("id", "")),
            str(received),
            filt,
            name,
            socials,
            mcap_s,
            fees_s,
            str(m.get("mint") or ""),
            reasons,
        )
    console.print(table)


def _fee_bits(metrics: dict, fees: object) -> str:
    """tracker fee label for the follow line. this number is the gate."""
    bits = ""
    shown = fees if isinstance(fees, (int, float)) else metrics.get("tracker_fees_sol")
    if isinstance(shown, (int, float)):
        bits += f" tracker~{shown:.2f}SOL"
    elif "estimated_global_fees_sol" in metrics or "tracker_fees_sol" in metrics:
        bits += " tracker~?"
    if isinstance(shown, (int, float)) and (
        metrics.get("fees_check_needed") or shown < 2.25
    ):
        bits += " [yellow]CHECK[/yellow]"
    return bits


def _print_follow_migration(m: dict) -> None:
    """one migration line in the live follow view."""
    ts = datetime.now().strftime("%H:%M:%S")
    mint = m.get("mint")
    passed = m.get("filter_passed")
    tag = (
        "[green]PASS[/green]"
        if passed is True
        else ("[red]FAIL[/red]" if passed is False else "[dim]…[/dim]")
    )
    reasons = m.get("filter_reasons") or []
    reason_s = ("; ".join(reasons))[:80] if reasons else ""
    metrics = m.get("filter_metrics") or {}
    meta = m.get("metadata") or metrics.get("metadata") or {}
    mcap = metrics.get("market_cap_usd")
    fees = metrics.get("estimated_global_fees_sol")
    name = m.get("name") or meta.get("name")
    socials = ",".join(meta.get("socials_present") or metrics.get("socials_present") or [])
    extra = ""
    if name:
        extra += f" name={name[:24]}"
    if socials:
        extra += f" socials={socials}"
    if isinstance(mcap, (int, float)):
        extra += f" mcap=${mcap:,.0f}"
    extra += _fee_bits(metrics, fees)
    console.print(
        f"[green]{ts}[/green] #{m.get('id')} {tag} mint={mint}{extra}"
        + (f" — {reason_s}" if reason_s and passed is False else "")
    )


def _follow_live(filtered: bool) -> None:
    """one connection. the daemon pushes a line when something happens."""
    from archetype.agent.live import print_agent_event

    settings = get_settings()
    url = f"{settings.base_url}/live?filtered={'true' if filtered else 'false'}"
    console.print(
        f"[dim]following {'filtered' if filtered else 'raw'} migrations "
        f"(ctrl+c to stop)…[/dim]"
    )
    console.print("[dim]waiting for the next migration or agent line[/dim]")
    timeout = httpx.Timeout(5.0, read=None)
    try:
        with httpx.stream("GET", url, timeout=timeout) as resp:
            if resp.status_code == 404:
                console.print(
                    "[red]this daemon has no live feed[/red]\n"
                    "restart it, then run migrations --follow again"
                )
                raise typer.Exit(code=1)
            if resp.status_code != 200:
                console.print(f"[red]live feed failed[/red] HTTP {resp.status_code}")
                raise typer.Exit(code=1)
            from archetype.agent.follow_hold import FollowHold

            hold = FollowHold()
            holding_said = False
            for line in resp.iter_lines():
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                try:
                    data = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                stream = data.get("stream")
                if stream == "hello":
                    if data.get("agent_running") is False:
                        console.print(
                            "[yellow]agent loop is stopped[/yellow] — "
                            "POST /agent/loop/start on the daemon to see thinking"
                        )
                    continue
                if stream == "migration":
                    mig = data.get("migration") or {}
                    if isinstance(mig, dict):
                        ready = hold.on_migration(mig)
                        if ready is None:
                            if not holding_said:
                                console.print(
                                    "[dim]holding migration lines until this coin is finished[/dim]"
                                )
                                holding_said = True
                        else:
                            _print_follow_migration(ready)
                    continue
                if stream == "agent":
                    ev = data.get("event") or {}
                    if isinstance(ev, dict):
                        kind = str(ev.get("kind") or "")
                        for held in hold.on_agent(kind):
                            _print_follow_migration(held)
                        print_agent_event(console, ev)
                        dumped = hold.after_agent(kind)
                        for held in dumped:
                            _print_follow_migration(held)
                        if dumped or kind == "thesis":
                            holding_said = False
    except httpx.ConnectError:
        console.print(
            f"[red]daemon not reachable at {settings.base_url}[/red]\n"
            "start it with: [bold]uv run python -m archetype.daemon[/bold]"
        )
        raise typer.Exit(code=1) from None
    except httpx.HTTPError as exc:
        console.print(f"[red]live feed failed:[/red] {exc}")
        raise typer.Exit(code=1) from None
    except KeyboardInterrupt:
        # dont hide filter results just because follow stopped mid-coin
        held = getattr(hold, "held", None) if "hold" in locals() else None
        if held:
            for row in hold.dump():
                _print_follow_migration(row)
        console.print("\n[dim]stopped following[/dim]")


@app.callback()
def main_callback() -> None:
    """Archetype CLI."""
    return None


@app.command("version")
def version_cmd() -> None:
    """print cli package version."""
    console.print(f"archetype {__version__}")


@app.command("status")
def status_cmd(
    json_out: bool = typer.Option(
        False,
        "--json",
        help="raw json from the daemon",
    ),
) -> None:
    """ask the daemon for health / db / phase status."""
    resp = _get("/status")
    if resp.status_code != 200:
        console.print(f"[red]status failed:[/red] HTTP {resp.status_code}")
        raise typer.Exit(code=1)

    data = resp.json()
    if json_out:
        console.print_json(data=data)
        return

    table = Table(title="Archetype daemon status")
    table.add_column("field", style="cyan")
    table.add_column("value")

    rows = [
        ("ok", str(data.get("ok"))),
        ("version", data.get("version")),
        ("phase", data.get("phase")),
        ("agent_state", data.get("agent_state")),
        ("llm_mode", data.get("llm_mode") or "local"),
        ("listen", f"{data.get('host')}:{data.get('port')}"),
        ("pumpportal_configured", str(data.get("pumpportal_configured"))),
        ("pumpportal_connected", str(data.get("pumpportal_connected"))),
        ("helius_configured", str(data.get("helius_configured"))),
        ("migrations_received", str(data.get("migrations_received"))),
        ("migrations_passed", str(data.get("migrations_passed"))),
        ("migrations_rejected", str(data.get("migrations_rejected"))),
        ("backlog_pending", str(data.get("backlog_pending"))),
        ("migrations_buffered", str(data.get("migrations_buffered"))),
        ("pumpportal_last_error", str(data.get("pumpportal_last_error"))),
        ("active_context_db", data.get("active_context_db")),
        ("active_context_ok", str(data.get("active_context_ok"))),
        ("trading_ledger_db", data.get("trading_ledger_db")),
        ("trading_ledger_ok", str(data.get("trading_ledger_ok"))),
        ("message", data.get("message")),
        ("server_time", data.get("server_time")),
    ]
    for field, value in rows:
        table.add_row(field, str(value))

    console.print(table)
    if not data.get("ok"):
        raise typer.Exit(code=2)


@app.command("health")
def health_cmd() -> None:
    """quick liveness check."""
    resp = _get("/health")
    if resp.status_code != 200:
        console.print(f"[red]unhealthy[/red] HTTP {resp.status_code}")
        raise typer.Exit(code=1)
    console.print(f"[green]ok[/green] {resp.json()}")


@app.command("migrations")
def migrations_cmd(
    limit: int = typer.Option(20, "--limit", "-n", help="how many recent events"),
    follow: bool = typer.Option(
        False,
        "--follow",
        "-f",
        help="stay connected. prints each migration and agent line as it happens",
    ),
    filtered: bool = typer.Option(
        False,
        "--filtered",
        help="only show migrations that passed on-chain filters",
    ),
    trade: bool = typer.Option(
        False,
        "--trade",
        help="interactive watch/reject stream over filter-passed backlog "
        "(implies --filtered; polls sqlite, no extra daemon load)",
    ),
    json_out: bool = typer.Option(False, "--json", help="raw json"),
) -> None:
    """show recent PumpPortal migrations (raw or filtered)."""
    if trade:
        if not filtered:
            console.print(
                "[dim]--trade implies --filtered "
                "(only backlog PASSes)[/dim]"
            )
            filtered = True
        if follow:
            console.print(
                "[yellow]--follow ignored with --trade[/yellow]"
            )
        if json_out:
            console.print("[yellow]--json ignored with --trade[/yellow]")
        from archetype.agent import run_filtered_trade_stream

        run_filtered_trade_stream(get_settings(), console)
        return

    q = f"limit={limit}&filtered={'true' if filtered else 'false'}"
    if not follow:
        resp = _get(f"/migrations?{q}")
        if resp.status_code != 200:
            console.print(f"[red]failed:[/red] HTTP {resp.status_code}")
            raise typer.Exit(code=1)
        data = resp.json()
        if json_out:
            console.print_json(data=data)
            return
        mode = "FILTERED" if filtered else "RAW (unfiltered)"
        console.print(
            f"[bold]{mode}[/bold]  connected={data.get('connected')}  "
            f"showing {data.get('count', 0)} event(s)"
        )
        _print_migration_rows(data.get("migrations") or [], show_filter=True)
        return

    _follow_live(filtered)


@app.command("backlog")
def backlog_cmd(
    limit: int = typer.Option(50, "--limit", "-n", help="max pending items to show"),
    json_out: bool = typer.Option(False, "--json", help="raw json"),
) -> None:
    """list pending migration backlog (FIFO, oldest first)."""
    resp = _get(f"/backlog?limit={limit}")
    if resp.status_code != 200:
        console.print(f"[red]failed:[/red] HTTP {resp.status_code}")
        raise typer.Exit(code=1)
    data = resp.json()
    if json_out:
        console.print_json(data=data)
        return
    items = data.get("items") or []
    console.print(f"[bold]BACKLOG[/bold]  pending={data.get('count', 0)}")
    if not items:
        console.print("[dim]empty — waiting for filter PASSes[/dim]")
        return
    table = Table(title="Migration backlog (oldest → newest)")
    table.add_column("#", style="cyan")
    table.add_column("queued")
    table.add_column("name")
    table.add_column("mcap$")
    table.add_column("feesSOL")
    table.add_column("socials")
    table.add_column("mint")
    for it in items:
        info = it.get("coin_info") or {}
        ts = str(it.get("timestamp") or "")[:19]
        mcap = info.get("market_cap_usd")
        fees = info.get("estimated_global_fees_sol")
        socials = ",".join(info.get("socials_present") or [])
        table.add_row(
            str(it.get("id", "")),
            ts,
            str(info.get("name") or "")[:20],
            f"{mcap:,.0f}" if isinstance(mcap, (int, float)) else "",
            f"{fees:.2f}" if isinstance(fees, (int, float)) else "",
            socials,
            str(it.get("mint") or ""),
        )
    console.print(table)


@app.command("watch")
def watch_cmd(
    mint: str = typer.Argument(..., help="token mint address to watch"),
    once: bool = typer.Option(
        False,
        "--once",
        help="print one snapshot and exit",
    ),
    trade: bool = typer.Option(
        False,
        "--trade",
        help="watch this mint and trade it live (buy / sell / set profit|loss)",
    ),
) -> None:
    """
    live PumpSwap FDV for a mint (inline) — Helius WS runs in this CLI process.

    if the daemon has an open paper position on that mint, also shows value + PnL.
    --trade adds the same buy / sell commands as migrations --trade.
    """
    import logging

    from archetype.execution import format_position_header, format_watch_line, run_inline_watch
    from archetype.filters.helius import HeliusRpc
    from archetype.price import fetch_price_tick

    settings = get_settings()
    if not settings.helius_api_key.strip():
        console.print("[red]ARCHETYPE_HELIUS_API_KEY not set[/red]")
        raise typer.Exit(code=1)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    rpc = HeliusRpc(settings.helius_api_key)
    mint = mint.strip()
    ledger = settings.resolved_trading_ledger_db()

    if trade:
        if once:
            console.print("[yellow]--once ignored with --trade[/yellow]")
        from archetype.agent import run_watch_trade

        run_watch_trade(settings, console, mint)
        return

    # position comes from daemon (single writer); price WS stays local
    pos = None
    try:
        resp = httpx.get(
            f"{settings.base_url}/paper/position/{mint}", timeout=10.0
        )
        if resp.status_code == 200:
            data = resp.json() or {}
            pos = _position_from_api(data.get("position"))
    except httpx.HTTPError:
        console.print(
            "[dim]daemon unreachable — watch is price-only "
            "(start daemon for position PnL)[/dim]"
        )

    try:
        if once:
            tick = fetch_price_tick(
                rpc,
                mint,
                known_pool=pos.pool if pos else None,
                name=pos.name if pos else None,
                symbol=pos.symbol if pos else None,
                ledger_path=ledger,
            )
            label = tick.name or tick.symbol or mint[:8]
            console.print(
                f"[bold]watching[/bold] {label}  mint={mint}"
                + ("  [position]" if pos else "")
            )
            if pos is not None:
                console.print(format_position_header(pos))
            console.print(format_watch_line(tick, pos))
            return

        run_inline_watch(
            rpc,
            mint,
            console,
            position=pos,
            ledger_path=ledger,
            daemon_base_url=settings.base_url,
        )
    except KeyboardInterrupt:
        console.print("\n[dim]stopped watching[/dim]")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]watch failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc


@app.command("peek")
def peek_cmd(
    mint: str = typer.Argument(..., help="token mint to peek"),
) -> None:
    """one-shot FDV/price via daemon agent API (same tool the LLM will call)."""
    mint = mint.strip()
    resp = _post("/agent/peek", {"mint": mint}, timeout=60.0)
    if resp.status_code != 200:
        _api_error(resp, "peek")
    d = resp.json() or {}
    label = d.get("symbol") or d.get("name") or mint[:8]
    console.print(
        f"[bold]peek[/bold] {label}  "
        f"FDV=${float(d.get('fdv_usd') or 0):,.0f}  "
        f"price={float(d.get('price_sol') or 0):.10g} SOL  "
        f"pool={float(d.get('pool_sol') or 0):.2f} SOL"
    )
    if d.get("holding"):
        pnl = float(d.get("pnl_sol") or 0)
        pct = float(d.get("pnl_pct") or 0)
        sign = "+" if pct >= 0 else ""
        color = "green" if pnl >= 0 else "red"
        console.print(
            f"[{color}]holding value={float(d.get('value_sol') or 0):.4f} SOL  "
            f"PnL={sign}{pnl:.4f} SOL ({sign}{pct:.2f}%)[/{color}]"
        )
        tp, sl = d.get("profit_pct"), d.get("loss_pct")
        if tp is not None or sl is not None:
            console.print(
                f"[yellow]TP="
                f"{('+' + str(tp) + '%') if tp is not None else '—'}  "
                f"SL={('-' + str(sl) + '%') if sl is not None else '—'}[/yellow]"
            )


@app.command("buy")
def buy_cmd(
    mint: str = typer.Argument(..., help="token mint to buy"),
    sol: float = typer.Argument(..., help="SOL to spend (paper)"),
    no_track: bool = typer.Option(
        False,
        "--no-track",
        help="skip live watch after fill",
    ),
) -> None:
    """paper-buy via daemon, then optional local live FDV/PnL watch."""
    import logging

    from archetype.execution import format_position_header, run_inline_watch
    from archetype.filters.helius import HeliusRpc

    mint = mint.strip()
    resp = _post("/paper/buy", {"mint": mint, "sol": sol}, timeout=90.0)
    if resp.status_code != 200:
        _api_error(resp, "buy failed")

    fill = (resp.json() or {}).get("fill") or {}
    label = fill.get("symbol") or fill.get("name") or mint[:8]
    console.print(
        f"[green]BOUGHT[/green] {label}  "
        f"spent={float(fill.get('sol') or 0):.4f} SOL  "
        f"tokens={float(fill.get('tokens') or 0):,.4f}  "
        f"@ {float(fill.get('price_sol') or 0):.10g} SOL  "
        f"FDV=${float(fill.get('fdv_usd') or 0):,.0f}"
        f"{_impact_bit(fill)}"
    )
    pos = _position_from_api(fill.get("position"))
    console.print(
        f"[dim]wallet={float(fill.get('wallet_sol') or 0):.4f} SOL[/dim]"
    )
    if pos is not None:
        console.print(format_position_header(pos))

    if not no_track and pos is not None:
        settings = get_settings()
        if not settings.helius_api_key.strip():
            console.print("[yellow]no helius key — skip live watch[/yellow]")
            return
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        rpc = HeliusRpc(settings.helius_api_key)
        run_inline_watch(
            rpc,
            mint,
            console,
            position=pos,
            ledger_path=settings.resolved_trading_ledger_db(),
            daemon_base_url=settings.base_url,
        )


@app.command("set-profit")
def set_profit_cmd(
    mint: str = typer.Argument(..., help="token mint with open position"),
    pct: str = typer.Argument(
        ..., help="take-profit %% (e.g. 50), or 'clear'"
    ),
) -> None:
    """set / clear take-profit %% — daemon monitors and auto-sells on hit."""
    mint = mint.strip()
    body: dict = {"mint": mint}
    if pct.strip().lower() in ("clear", "off", "none", "0"):
        body["clear_profit"] = True
    else:
        try:
            body["profit_pct"] = float(pct)
        except ValueError:
            console.print(f"[red]bad %:[/red] {pct}")
            raise typer.Exit(code=1)
    resp = _post("/paper/tpsl", body, timeout=30.0)
    if resp.status_code != 200:
        _api_error(resp, "set-profit")
    data = resp.json() or {}
    tp = data.get("profit_pct")
    sl = data.get("loss_pct")
    console.print(
        f"[yellow]TPSL[/yellow] mint={mint}  "
        f"TP={('+' + str(tp) + '%') if tp is not None else '—'}  "
        f"SL={('-' + str(sl) + '%') if sl is not None else '—'}  "
        f"[{'monitoring' if data.get('monitoring') else 'idle'}]"
    )


@app.command("set-loss")
def set_loss_cmd(
    mint: str = typer.Argument(..., help="token mint with open position"),
    pct: str = typer.Argument(
        ..., help="stop-loss %% magnitude (e.g. 20 → −20%), or 'clear'"
    ),
) -> None:
    """set / clear stop-loss %% — daemon monitors and auto-sells on hit."""
    mint = mint.strip()
    body: dict = {"mint": mint}
    if pct.strip().lower() in ("clear", "off", "none", "0"):
        body["clear_loss"] = True
    else:
        try:
            body["loss_pct"] = float(pct)
        except ValueError:
            console.print(f"[red]bad %:[/red] {pct}")
            raise typer.Exit(code=1)
    resp = _post("/paper/tpsl", body, timeout=30.0)
    if resp.status_code != 200:
        _api_error(resp, "set-loss")
    data = resp.json() or {}
    tp = data.get("profit_pct")
    sl = data.get("loss_pct")
    console.print(
        f"[yellow]TPSL[/yellow] mint={mint}  "
        f"TP={('+' + str(tp) + '%') if tp is not None else '—'}  "
        f"SL={('-' + str(sl) + '%') if sl is not None else '—'}  "
        f"[{'monitoring' if data.get('monitoring') else 'idle'}]"
    )


@app.command("sell")
def sell_cmd(
    mint: str = typer.Argument(..., help="token mint to sell"),
    amount: str | None = typer.Argument(
        None,
        help="omit=100%%, number=percent, 'init'=recover first buy, or SOL with unit",
    ),
    unit: str | None = typer.Argument(
        None,
        help="pass 'sol' to treat amount as SOL (e.g. sell <mint> 5 sol)",
    ),
) -> None:
    """
    paper-sell via daemon.

    examples:
      sell <mint>           → full exit
      sell <mint> 25        → sell 25%
      sell <mint> init      → sell first-buy SOL (fails if underwater)
      sell <mint> 5 sol     → sell 5 SOL worth
    """
    mint = mint.strip()
    body: dict = {"mint": mint, "initials": False}

    if amount is not None:
        raw = amount.strip().lower()
        unit_l = unit.strip().lower() if unit else None
        if unit_l is not None and unit_l not in ("sol", "sols"):
            console.print(f"[red]unknown unit:[/red] {unit} (use 'sol' or omit)")
            raise typer.Exit(code=1)
        if raw == "init":
            if unit_l is not None:
                console.print("[red]sell init takes no unit[/red]")
                raise typer.Exit(code=1)
            body["initials"] = True
        elif unit_l in ("sol", "sols"):
            try:
                body["sol_amount"] = float(raw)
            except ValueError as exc:
                console.print(f"[red]invalid SOL amount:[/red] {amount}")
                raise typer.Exit(code=1) from exc
        else:
            try:
                body["percent"] = float(raw)
            except ValueError as exc:
                console.print(
                    f"[red]invalid amount:[/red] {amount} "
                    "(use a percent, 'init', or '<n> sol')"
                )
                raise typer.Exit(code=1) from exc

    resp = _post("/paper/sell", body, timeout=90.0)
    if resp.status_code != 200:
        _api_error(resp, "sell failed")

    fill = (resp.json() or {}).get("fill") or {}
    label = fill.get("symbol") or fill.get("name") or mint[:8]
    pnl = float(fill.get("pnl_sol") or 0.0)
    pct = float(fill.get("pnl_pct") or 0.0)
    color = "green" if pnl >= 0 else "red"
    sign = "+" if pnl >= 0 else ""
    mode = fill.get("mode") or "full"
    mode_tag = f" ({mode})" if mode != "full" else ""
    console.print(
        f"[{color}]SOLD[/{color}]{mode_tag} {label}  "
        f"proceeds={float(fill.get('sol') or 0):.4f} SOL  "
        f"PnL={sign}{pnl:.4f} SOL ({sign}{pct:.2f}%)  "
        f"@ {float(fill.get('price_sol') or 0):.10g} SOL  "
        f"FDV=${float(fill.get('fdv_usd') or 0):,.0f}"
        f"{_impact_bit(fill)}"
    )
    pos = fill.get("position")
    if pos:
        bought = float(pos.get("bought_sol") or pos.get("cost_sol") or 0)
        sold = float(pos.get("sold_sol") or 0)
        sold_bit = f"  sold={sold:.4f} SOL" if sold > 1e-9 else ""
        console.print(
            f"[dim]wallet={float(fill.get('wallet_sol') or 0):.4f} SOL  "
            f"bought={bought:.4f} SOL{sold_bit}  "
            f"tokens left={float(pos.get('tokens') or 0):,.4f}[/dim]"
        )
    else:
        console.print(
            f"[dim]wallet={float(fill.get('wallet_sol') or 0):.4f} SOL[/dim]"
        )


def _impact_bit(fill: dict) -> str:
    """"  impact=2.31%" for a fill that went through the pool maths, empty for a spot fill."""
    imp = fill.get("impact_pct")
    return f"  impact={float(imp):.2f}%" if isinstance(imp, (int, float)) else ""


balance_app = typer.Typer(
    help="mock SOL wallet + open positions (via daemon)",
    no_args_is_help=False,
)
app.add_typer(balance_app, name="balance")


@balance_app.callback(invoke_without_command=True)
def balance_cmd(ctx: typer.Context) -> None:
    """show cash SOL + open positions (daemon marks prices)."""
    if ctx.invoked_subcommand is not None:
        return

    resp = _get("/paper/balance", timeout=60.0)
    if resp.status_code != 200:
        _api_error(resp, "balance failed")
    data = resp.json() or {}
    cash = float(data.get("cash_sol") or 0)
    positions = data.get("positions") or []

    console.print(f"[bold]paper wallet[/bold]  cash=[cyan]{cash:.4f} SOL[/cyan]")
    if not positions:
        console.print("[dim]no open positions[/dim]")
        return

    table = Table(title="Open positions")
    table.add_column("symbol")
    table.add_column("name")
    table.add_column("mint")
    table.add_column("bought SOL", justify="right")
    table.add_column("sold SOL", justify="right")
    table.add_column("value SOL", justify="right")
    table.add_column("PnL %", justify="right")
    table.add_column("FDV$", justify="right")

    for p in positions:
        sold = float(p.get("sold_sol") or 0)
        table.add_row(
            p.get("symbol") or "?",
            (p.get("name") or "")[:20],
            str(p.get("mint") or ""),
            f"{float(p.get('bought_sol') or p.get('cost_sol') or 0):.4f}",
            f"{sold:.4f}" if sold > 1e-9 else "—",
            f"{float(p.get('value_sol') or 0):.4f}",
            f"{float(p.get('pnl_pct') or 0):+.2f}%",
            f"{float(p.get('fdv_usd') or 0):,.0f}",
        )

    console.print(table)


@balance_app.command("add")
def balance_add_cmd(
    sol: float = typer.Argument(..., help="SOL to add to paper wallet"),
) -> None:
    """add mock SOL via daemon."""
    resp = _post("/paper/balance/add", {"sol": sol})
    if resp.status_code != 200:
        _api_error(resp, "add failed")
    data = resp.json() or {}
    console.print(
        f"[green]added[/green] {sol:.4f} SOL → "
        f"balance={float(data.get('cash_sol') or 0):.4f} SOL"
    )


@balance_app.command("reset")
def balance_reset_cmd(
    start: float = typer.Option(
        100.0,
        "--start",
        help="SOL balance after reset (also clears open positions)",
    ),
) -> None:
    """reset paper wallet via daemon."""
    resp = _post("/paper/balance/reset", {"start": start})
    if resp.status_code != 200:
        _api_error(resp, "reset failed")
    data = resp.json() or {}
    console.print(
        f"[green]reset[/green] wallet → {float(data.get('cash_sol') or 0):.4f} SOL "
        f"(open positions cleared)"
    )


@app.command("dashboard")
def dashboard_cmd(
    open_browser: bool = typer.Option(
        True,
        "--open/--no-open",
        help="open the dashboard in a browser",
    ),
    port: int = typer.Option(8787, help="dashboard port (daemon stays on its own port)"),
) -> None:
    """
    local dashboard for live status, history, portfolio, and device health.

    reads this machine's data. does not start the daemon or the agent.
    """
    from archetype.dashboard import DASHBOARD_HOST
    from archetype.dashboard.app import run as run_dashboard

    console.print(
        f"[cyan]dashboard[/cyan] http://{DASHBOARD_HOST}:{port}/ "
        "(daemon is separate — start it yourself if you want the live page)"
    )
    run_dashboard(host=DASHBOARD_HOST, port=port, open_browser=open_browser)


@app.command("archive-runs")
def archive_runs_cmd() -> None:
    """
    move the current live run data into data/archive/<date>-old-runs.

    the daemon has to be stopped first. kol wallet files stay where they are.
    """
    from archetype.training.archive import archive_old_runs

    try:
        dest = archive_old_runs()
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from None
    console.print(f"[green]archived old runs[/green] → {dest}")


@app.command("stop")
def stop_cmd(
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="skip http shutdown and SIGTERM via pidfile only",
    ),
) -> None:
    """stop the local daemon and free the port."""
    settings = get_settings()
    pid_path = pidfile_path(settings.data_dir)

    if not force:
        try:
            resp = httpx.post(f"{settings.base_url}/shutdown", timeout=3.0)
            if resp.status_code == 200:
                console.print("[green]shutdown requested[/green] via HTTP")
                time.sleep(0.6)
                ok, msg = stop_daemon(pid_path, timeout_sec=3.0)
                if ok:
                    console.print(f"[green]{msg}[/green]")
                else:
                    console.print("[green]daemon stopped; port freed[/green]")
                return
        except httpx.HTTPError:
            pass

    ok, msg = stop_daemon(pid_path)
    if ok:
        console.print(f"[green]{msg}[/green]")
    else:
        console.print(f"[yellow]{msg}[/yellow]")
        console.print(
            "if the port is still busy: "
            f"[bold]ss -tlnp | grep {settings.port}[/bold]"
        )
        raise typer.Exit(code=1)


def run() -> None:
    """entrypoint helper."""
    app()


if __name__ == "__main__":
    app()
