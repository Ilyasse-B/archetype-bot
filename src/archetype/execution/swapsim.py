"""
constant-product swap maths for the paper fills.

all amounts are ui units (sol and tokens, not lamports), reserves are the effective ones
from the tick (pumpswap = vault + virtual quote). no network fee and no pool fee yet,
pool_fee_bps is the hook so the fee tiers can be added later without touching callers.

impact_pct is always the cost to us, so it is >= 0 for both a buy and a sell.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("archetype.swapsim")
_warned_fee_flag = False


@dataclass(frozen=True)
class SwapQuote:
    """result of one simulated swap."""

    # tokens for a buy, sol for a sell
    amount_out: float
    # sol per token actually paid or received
    effective_price: float
    # reserves quote / base before the swap
    spot_price: float
    # how much worse than spot the fill is, in percent
    impact_pct: float


def pool_fee_bps(tick: Any = None, *, enabled: bool = False) -> int:
    """
    pool fee in bps. 0 for now, the flag is only a placeholder for the real fee tiers.

    asking for fees before they exist logs once and still returns 0.
    """
    global _warned_fee_flag
    if enabled and not _warned_fee_flag:
        _warned_fee_flag = True
        log.warning("paper_pool_fee_enabled is on but pool fees are not built yet, using 0")
    return 0


def spot_price(base_reserve: float, quote_reserve: float) -> float:
    """quote per base straight from the reserves."""
    if base_reserve <= 0 or quote_reserve <= 0:
        raise ValueError("reserves must be > 0")
    return quote_reserve / base_reserve


def simulate_buy(
    spend_quote: float,
    base_reserve: float,
    quote_reserve: float,
    *,
    fee_bps: int = 0,
) -> SwapQuote:
    """spend this much quote (sol) for base tokens. out = B * in / (Q + in)."""
    if spend_quote <= 0:
        raise ValueError("spend must be > 0")
    spot = spot_price(base_reserve, quote_reserve)
    net_in = spend_quote * (1.0 - fee_bps / 10_000.0)
    tokens = base_reserve * net_in / (quote_reserve + net_in)
    eff = spend_quote / tokens
    return SwapQuote(
        amount_out=tokens,
        effective_price=eff,
        spot_price=spot,
        impact_pct=(eff / spot - 1.0) * 100.0,
    )


def simulate_sell(
    base_in: float,
    base_reserve: float,
    quote_reserve: float,
    *,
    fee_bps: int = 0,
) -> SwapQuote:
    """sell this many tokens for quote (sol). out = Q * in / (B + in)."""
    if base_in <= 0:
        raise ValueError("amount sold must be > 0")
    spot = spot_price(base_reserve, quote_reserve)
    out = quote_reserve * base_in / (base_reserve + base_in)
    out *= 1.0 - fee_bps / 10_000.0
    eff = out / base_in
    return SwapQuote(
        amount_out=out,
        effective_price=eff,
        spot_price=spot,
        impact_pct=(1.0 - eff / spot) * 100.0,
    )


def base_for_quote_out(
    quote_out: float,
    base_reserve: float,
    quote_reserve: float,
    *,
    fee_bps: int = 0,
) -> float:
    """tokens that have to be sold to receive this much sol. inverse of simulate_sell."""
    gross = quote_out / (1.0 - fee_bps / 10_000.0)
    if gross >= quote_reserve:
        raise ValueError("pool cannot pay that much")
    return base_reserve * gross / (quote_reserve - gross)


def reserves_of(tick: Any) -> tuple[float, float] | None:
    """(base, quote) reserves off a tick, or None when they are not real (cli hint ticks etc)."""
    if tick is None or not getattr(tick, "reserves_real", True):
        return None
    base = float(getattr(tick, "pool_base_ui", 0.0) or 0.0)
    quote = float(getattr(tick, "quote_reserve_sol", 0.0) or 0.0)
    if base <= 0 or quote <= 0:
        return None
    return base, quote


def quote_buy(tick: Any, spend_sol: float, *, fee_bps: int = 0) -> SwapQuote | None:
    """buy quote from a tick's reserves. None means fill at spot instead."""
    res = reserves_of(tick)
    if res is None:
        return None
    return simulate_buy(spend_sol, res[0], res[1], fee_bps=fee_bps)


def quote_sell(tick: Any, tokens: float, *, fee_bps: int = 0) -> SwapQuote | None:
    """sell quote from a tick's reserves. None means fill at spot instead."""
    res = reserves_of(tick)
    if res is None or tokens <= 0:
        return None
    return simulate_sell(tokens, res[0], res[1], fee_bps=fee_bps)
