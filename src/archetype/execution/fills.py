"""
paper buy/sell fills against the live pool reserves (price impact, no fees yet).

a buy of size X gets the tokens a constant-product swap would give, a sell gets what the
whole sell would return, so size moves the fill price. take-profit / stop-loss still
trigger on the spot move (see track.trigger_pct), the fill just pays the exit impact.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from archetype.execution.excursion import settle as settle_excursion
from archetype.execution.excursion import start_tracking
from archetype.execution.ledger import finalize_round, open_round, record_fill
from archetype.execution.wallet import (
    Position,
    delete_position,
    get_balance,
    get_position,
    list_positions,
    set_balance,
    upsert_position,
)
from archetype.execution.swapsim import (
    base_for_quote_out,
    pool_fee_bps,
    quote_buy,
    quote_sell,
    reserves_of,
)
from archetype.execution.track import round_mark
from archetype.filters.helius import HeliusRpc
from archetype.filters.sol_price import get_sol_usd
from archetype.price.models import PriceTick
from archetype.price.resolve import ResolvedPool, resolve_pool
from archetype.price.snapshot import fetch_price_tick, fetch_price_tick_resolved

log = logging.getLogger("archetype.fills")

# dust leftover → treat as full close
_DUST_TOKENS = 1e-9


def _fee_bps(tick: PriceTick) -> int:
    """pool fee for the sim. 0 until the fee tiers are built."""
    from archetype.config import get_settings

    return pool_fee_bps(tick, enabled=bool(get_settings().paper_pool_fee_enabled))


def _warn_impact(side: str, mint: str, impact_pct: float | None) -> None:
    """just a log line when one fill moves the pool a lot. never blocks the fill."""
    from archetype.config import get_settings

    limit = float(get_settings().paper_impact_warn_pct)
    if impact_pct is not None and impact_pct > limit:
        log.warning(
            "BIG IMPACT %s %s: %.1f%% (warn above %.1f%%)", side, mint, impact_pct, limit
        )


@dataclass
class FillResult:
    """outcome of a paper buy or sell."""

    side: str  # buy | sell
    mint: str
    sol: float
    tokens: float
    price_sol: float
    fdv_usd: float
    position: Position | None
    wallet_sol: float
    pnl_sol: float | None = None
    pnl_pct: float | None = None
    name: str | None = None
    symbol: str | None = None
    mode: str = "full"  # full | percent | sol | init
    resolved: ResolvedPool | None = None
    round_id: int | None = None
    fill_id: int | None = None
    # price_sol above is what we paid / got per token. this is the pool spot at the fill
    # and how much worse the fill was than it (None = no reserves, filled at spot).
    spot_price_sol: float | None = None
    impact_pct: float | None = None


@dataclass
class MarkedPosition:
    """open position + one-shot mark-to-market."""

    position: Position
    price_sol: float
    fdv_usd: float
    value_sol: float
    pnl_sol: float
    pnl_pct: float
    name: str | None
    symbol: str | None


def _price_kwargs(ledger_path: Path, pos: Position | None = None) -> dict:
    """shared resolve hints from an open position / ledger cache."""
    return {
        "ledger_path": ledger_path,
        "known_pool": pos.pool if pos else None,
        "name": pos.name if pos else None,
        "symbol": pos.symbol if pos else None,
    }


def buy(
    ledger_path: Path,
    rpc: HeliusRpc,
    mint: str,
    size_sol: float,
    *,
    tick: PriceTick | None = None,
    resolved: ResolvedPool | None = None,
    name: str | None = None,
    symbol: str | None = None,
    known_pool: str | None = None,
) -> FillResult:
    """
    spend size_sol of mock cash against the pool's live reserves.

    tokens come from a constant-product swap of size_sol (price impact, no fees). a tick
    without real reserves (cli hint) fills at spot like before.
    rebuy on same mint averages cost basis; initial_cost_sol stays.

    pass tick (e.g. last CLI watch price) to fill at what the user saw.
    name/symbol/known_pool are hints when daemon resolves itself.
    """
    if size_sol <= 0:
        raise ValueError("buy size must be > 0")

    bal = get_balance(ledger_path)
    if size_sol > bal + 1e-12:
        raise ValueError(
            f"insufficient balance: need {size_sol:.4f} SOL, have {bal:.4f} SOL"
        )

    existing = get_position(ledger_path, mint)
    hint_name = name or (existing.name if existing else None)
    hint_symbol = symbol or (existing.symbol if existing else None)
    hint_pool = known_pool or (existing.pool if existing else None)

    if tick is None:
        tick, resolved = fetch_price_tick_resolved(
            rpc,
            mint,
            resolved=resolved,
            ledger_path=ledger_path,
            known_pool=hint_pool,
            name=hint_name,
            symbol=hint_symbol,
        )
    else:
        # still resolve pool for position storage if we dont have one
        if resolved is None and (hint_pool or not existing):
            try:
                resolved = resolve_pool(
                    rpc,
                    mint,
                    known_pool=hint_pool or (tick.pool or None),
                    name=hint_name or tick.name,
                    symbol=hint_symbol or tick.symbol,
                    ledger_path=ledger_path,
                    skip_das=bool(
                        (hint_name or tick.name)
                        and (hint_symbol or tick.symbol)
                    ),
                )
            except Exception:  # noqa: BLE001
                resolved = None
        # overlay labels onto the client tick
        if not tick.name and (hint_name or (resolved.name if resolved else None)):
            tick.name = hint_name or (resolved.name if resolved else None)
        if not tick.symbol and (
            hint_symbol or (resolved.symbol if resolved else None)
        ):
            tick.symbol = hint_symbol or (
                resolved.symbol if resolved else None
            )

    if tick.price_sol <= 0:
        raise ValueError("invalid price")

    spot = float(tick.price_sol)
    quote = quote_buy(tick, size_sol, fee_bps=_fee_bps(tick))
    if quote is None:
        tokens_bought = size_sol / spot
        fill_price = spot
        impact_pct = None
    else:
        tokens_bought = quote.amount_out
        fill_price = quote.effective_price
        impact_pct = quote.impact_pct
        _warn_impact("buy", mint, impact_pct)

    if existing:
        new_tokens = existing.tokens + tokens_bought
        new_cost = existing.cost_sol + size_sol
        entry_price = new_cost / new_tokens if new_tokens > 0 else fill_price
        # spot-equivalent tokens, so the average entry spot stays a cost-weighted one
        spot_tokens = existing.cost_sol / existing.spot_entry + size_sol / spot
        entry_spot = new_cost / spot_tokens
        name = tick.name or existing.name or hint_name
        symbol = tick.symbol or existing.symbol or hint_symbol
        if existing.entry_fdv_usd is not None and existing.cost_sol > 0:
            entry_fdv = (
                existing.entry_fdv_usd * existing.cost_sol + tick.fdv_usd * size_sol
            ) / new_cost
        else:
            entry_fdv = tick.fdv_usd
        initial_cost = existing.initial_cost_sol
        bought_sol = existing.bought_sol + size_sol
        sold_sol = existing.sold_sol
        round_id = existing.round_id
        if round_id is None:
            # legacy open bag — start a round now
            round_id = open_round(
                ledger_path,
                mint=mint,
                name=name,
                symbol=symbol,
                pool=tick.pool or existing.pool,
                entry_price_sol=existing.entry_price_sol,
                entry_fdv_usd=existing.entry_fdv_usd,
            )
    else:
        new_tokens = tokens_bought
        new_cost = size_sol
        entry_price = fill_price
        entry_spot = spot
        name = tick.name or hint_name
        symbol = tick.symbol or hint_symbol
        entry_fdv = tick.fdv_usd
        initial_cost = size_sol
        bought_sol = size_sol
        sold_sol = 0.0
        round_id = open_round(
            ledger_path,
            mint=mint,
            name=name,
            symbol=symbol,
            pool=(
                (tick.pool or None)
                or (resolved.pool.address if resolved else None)
                or hint_pool
            ),
            entry_price_sol=entry_price,
            entry_fdv_usd=entry_fdv,
        )

    # both new bags and add-to-position need this — it used to live
    # only on the new-bag branch, so a second buy crashed
    pool_addr = (
        (tick.pool or None)
        or (resolved.pool.address if resolved else None)
        or hint_pool
        or (existing.pool if existing else None)
    )

    entry_impact = (entry_price / entry_spot - 1.0) * 100.0 if quote is not None else None
    new_bal = set_balance(ledger_path, bal - size_sol)
    pos = upsert_position(
        ledger_path,
        mint=mint,
        name=name,
        symbol=symbol,
        tokens=new_tokens,
        cost_sol=new_cost,
        entry_price_sol=entry_price,
        entry_fdv_usd=entry_fdv,
        initial_cost_sol=initial_cost,
        pool=pool_addr,
        bought_sol=bought_sol,
        sold_sol=sold_sol,
        round_id=round_id,
        entry_spot_price_sol=entry_spot,
        entry_impact_pct=entry_impact,
    )
    start_tracking(ledger_path, mint, int(round_id), pos.spot_entry)
    fill_id = record_fill(
        ledger_path,
        round_id=int(round_id),
        mint=mint,
        side="buy",
        sol=size_sol,
        tokens=tokens_bought,
        price_sol=fill_price,
        fdv_usd=tick.fdv_usd,
        mode="buy",
        name=name,
        symbol=symbol,
        spot_price_sol=spot,
        impact_pct=impact_pct,
    )
    return FillResult(
        side="buy",
        mint=mint,
        sol=size_sol,
        tokens=tokens_bought,
        price_sol=fill_price,
        fdv_usd=tick.fdv_usd,
        position=pos,
        wallet_sol=new_bal,
        name=name,
        symbol=symbol,
        resolved=resolved,
        round_id=round_id,
        fill_id=fill_id,
        spot_price_sol=spot,
        impact_pct=impact_pct,
    )


def sell(
    ledger_path: Path,
    rpc: HeliusRpc,
    mint: str,
    *,
    percent: float | None = None,
    sol_amount: float | None = None,
    initials: bool = False,
    tick: PriceTick | None = None,
    resolved: ResolvedPool | None = None,
    name: str | None = None,
    symbol: str | None = None,
    known_pool: str | None = None,
    exit_reason: str | None = None,
) -> FillResult:
    """
    sell open position (full / % / SOL out / initials).

    - no args → 100%
    - percent=25 → 25% of tokens
    - sol_amount=5 → sell ~5 SOL worth of tokens
    - initials=True → sell enough to recover first-buy SOL; fails if underwater
    - exit_reason='tp'|'sl' → labels the fill when auto-exiting

    proceeds come from selling those tokens into the live reserves (price impact, no fees).
    a tick without real reserves fills at spot like before.
    pass tick to fill at the live watch price the user saw.
    """
    modes = sum(
        [
            percent is not None,
            sol_amount is not None,
            initials,
        ]
    )
    if modes > 1:
        raise ValueError("use only one of percent / sol amount / init")

    pos = get_position(ledger_path, mint)
    if pos is None:
        raise ValueError(f"no open position for {mint}")

    hint_name = name or pos.name
    hint_symbol = symbol or pos.symbol
    hint_pool = known_pool or pos.pool

    if tick is None:
        tick, resolved = fetch_price_tick_resolved(
            rpc,
            mint,
            resolved=resolved,
            ledger_path=ledger_path,
            known_pool=hint_pool,
            name=hint_name,
            symbol=hint_symbol,
        )
    else:
        if not tick.name:
            tick.name = hint_name
        if not tick.symbol:
            tick.symbol = hint_symbol
        if not tick.pool and hint_pool:
            tick.pool = hint_pool

    if tick.price_sol <= 0:
        raise ValueError("invalid price")

    spot = float(tick.price_sol)
    fee = _fee_bps(tick)
    res = reserves_of(tick)
    # what the whole bag would return right now (impact in), spot value if no reserves
    whole = quote_sell(tick, pos.tokens, fee_bps=fee)
    value_sol = whole.amount_out if whole is not None else pos.tokens * spot
    mode = "full"

    def _tokens_for(sol_out: float) -> float:
        """tokens to sell to get sol_out back, capped at the bag."""
        if res is None:
            need = sol_out / spot
        else:
            need = base_for_quote_out(sol_out, res[0], res[1], fee_bps=fee)
        return min(need, pos.tokens)

    if initials:
        mode = "init"
        init = float(pos.initial_cost_sol or 0.0)
        if init <= 0:
            raise ValueError(
                "no initials left to sell "
                "(already recovered, or initial size unknown)"
            )
        if value_sol + 1e-9 < init:
            raise ValueError(
                f"cannot sell initials at a loss: "
                f"position value={value_sol:.4f} SOL < "
                f"initials={init:.4f} SOL"
            )
        tokens_sold = _tokens_for(init)
        cost_sold = min(init, pos.cost_sol)
        new_initial = 0.0
    elif sol_amount is not None:
        mode = "sol"
        if sol_amount <= 0:
            raise ValueError("SOL amount must be > 0")
        if sol_amount > value_sol + 1e-9:
            raise ValueError(
                f"not enough position value: want {sol_amount:.4f} SOL, "
                f"have {value_sol:.4f} SOL"
            )
        tokens_sold = _tokens_for(sol_amount)
        frac = tokens_sold / pos.tokens if pos.tokens > 0 else 1.0
        cost_sold = pos.cost_sol * frac
        new_initial = pos.initial_cost_sol * (1.0 - frac)
    elif percent is not None:
        mode = "percent"
        if percent <= 0 or percent > 100:
            raise ValueError("percent must be in (0, 100]")
        frac = percent / 100.0
        tokens_sold = pos.tokens * frac
        cost_sold = pos.cost_sol * frac
        new_initial = pos.initial_cost_sol * (1.0 - frac)
    else:
        mode = "full"
        tokens_sold = pos.tokens
        cost_sold = pos.cost_sol
        new_initial = 0.0

    sold_quote = quote_sell(tick, tokens_sold, fee_bps=fee)
    if sold_quote is None:
        proceeds = tokens_sold * spot
        fill_price = spot
        impact_pct = None
    else:
        proceeds = sold_quote.amount_out
        fill_price = sold_quote.effective_price
        impact_pct = sold_quote.impact_pct
        _warn_impact("sell", mint, impact_pct)

    # auto-exit label overrides mode for the fill row
    if exit_reason in ("tp", "sl") and mode == "full":
        mode = exit_reason

    pnl_sol = proceeds - cost_sold
    pnl_pct = (pnl_sol / cost_sold * 100.0) if cost_sold > 0 else 0.0

    bal = get_balance(ledger_path)
    new_bal = set_balance(ledger_path, bal + proceeds)

    remaining_tokens = pos.tokens - tokens_sold
    remaining_cost = max(0.0, pos.cost_sol - cost_sold)

    label_name = tick.name or hint_name
    label_symbol = tick.symbol or hint_symbol
    pool_addr = (tick.pool or None) or hint_pool

    round_id = pos.round_id
    if round_id is None:
        round_id = open_round(
            ledger_path,
            mint=mint,
            name=label_name,
            symbol=label_symbol,
            pool=pool_addr,
            entry_price_sol=pos.entry_price_sol,
            entry_fdv_usd=pos.entry_fdv_usd,
        )

    fill_id = record_fill(
        ledger_path,
        round_id=int(round_id),
        mint=mint,
        side="sell",
        sol=proceeds,
        tokens=tokens_sold,
        price_sol=fill_price,
        fdv_usd=tick.fdv_usd,
        mode=mode,
        cost_basis_sol=cost_sold,
        pnl_sol=pnl_sol,
        name=label_name,
        symbol=label_symbol,
        spot_price_sol=spot,
        impact_pct=impact_pct,
    )

    if remaining_tokens <= _DUST_TOKENS or mode in ("full", "tp", "sl"):
        # last tick counts for peak / drawdown, then they go on the round row
        settle_excursion(ledger_path, mint, int(round_id), pos.spot_entry, spot)
        finalize_round(
            ledger_path,
            int(round_id),
            exit_price_sol=fill_price,
            exit_fdv_usd=tick.fdv_usd,
            name=label_name,
            symbol=label_symbol,
        )
        delete_position(ledger_path, mint)
        remaining_pos: Position | None = None
    else:
        entry_price = (
            remaining_cost / remaining_tokens
            if remaining_tokens > 0
            else pos.entry_price_sol
        )
        remaining_pos = upsert_position(
            ledger_path,
            mint=mint,
            name=label_name,
            symbol=label_symbol,
            tokens=remaining_tokens,
            cost_sol=remaining_cost,
            entry_price_sol=entry_price,
            entry_fdv_usd=pos.entry_fdv_usd,
            initial_cost_sol=max(0.0, new_initial),
            pool=pool_addr,
            bought_sol=pos.bought_sol,
            sold_sol=pos.sold_sol + proceeds,
            round_id=round_id,
        )

    return FillResult(
        side="sell",
        mint=mint,
        sol=proceeds,
        tokens=tokens_sold,
        price_sol=fill_price,
        fdv_usd=tick.fdv_usd,
        position=remaining_pos,
        wallet_sol=new_bal,
        pnl_sol=pnl_sol,
        pnl_pct=pnl_pct,
        name=label_name,
        symbol=label_symbol,
        mode=mode,
        resolved=resolved,
        round_id=round_id,
        fill_id=fill_id,
        spot_price_sol=spot,
        impact_pct=impact_pct,
    )


def mark_position(
    rpc: HeliusRpc,
    pos: Position,
    *,
    tick: PriceTick | None = None,
    ledger_path: Path | None = None,
) -> MarkedPosition:
    """one-shot mark-to-market for balance display."""
    if tick is None:
        tick = fetch_price_tick(
            rpc,
            pos.mint,
            known_pool=pos.pool,
            name=pos.name,
            symbol=pos.symbol,
            ledger_path=ledger_path,
        )
    value_sol, pnl_sol, pnl_pct = round_mark(pos, tick.price_sol, tick)
    return MarkedPosition(
        position=pos,
        price_sol=tick.price_sol,
        fdv_usd=tick.fdv_usd,
        value_sol=value_sol,
        pnl_sol=pnl_sol,
        pnl_pct=pnl_pct,
        name=tick.name or pos.name,
        symbol=tick.symbol or pos.symbol,
    )


def mark_all_positions(
    ledger_path: Path,
    rpc: HeliusRpc,
) -> list[MarkedPosition]:
    """
    mark every open position — shared SOL/USD + cached resolves.

    cheaper than N independent mark_position calls.
    """
    positions = list_positions(ledger_path)
    if not positions:
        return []
    sol_usd = get_sol_usd(rpc)
    out: list[MarkedPosition] = []
    for pos in positions:
        tick = fetch_price_tick(
            rpc,
            pos.mint,
            sol_usd=sol_usd,
            known_pool=pos.pool,
            name=pos.name,
            symbol=pos.symbol,
            ledger_path=ledger_path,
        )
        out.append(mark_position(rpc, pos, tick=tick, ledger_path=ledger_path))
    return out
