"""
buy sizing + floors, all measured against the coin's own migration market cap (M).

the ratio is live price / migration price in sol terms, so supply cancels and the
live number is on the same basis as the one stored at migration (fresh pumpswap pools
included, see price/models.py). usd levels are only for showing the agent.
"""

from __future__ import annotations

from typing import Any


def _pos(val: Any) -> float | None:
    """positive float or None."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    v = float(val)
    return v if v > 0 else None


def migration_price(coin: dict[str, Any] | None) -> float | None:
    """sol price stored at migration, None for old rows / mock coins without it."""
    if not isinstance(coin, dict):
        return None
    return _pos(coin.get("migration_price_sol"))


def live_ratio(price_sol: Any, coin: dict[str, Any] | None) -> float | None:
    """live price / migration price. None when either side is missing."""
    now = _pos(price_sol)
    base = migration_price(coin)
    if now is None or base is None:
        return None
    return now / base


def migration_mcap_usd_now(
    coin: dict[str, Any] | None, sol_usd: Any = None
) -> float | None:
    """M in usd. uses live sol/usd when we have it so it matches the mcap the agent sees."""
    if not isinstance(coin, dict):
        return None
    m_sol = _pos(coin.get("migration_mcap_sol"))
    usd = _pos(sol_usd)
    if m_sol is not None and usd is not None:
        return m_sol * usd
    return _pos(coin.get("migration_mcap_usd"))


def usd_levels(
    coin: dict[str, Any] | None, settings: Any, sol_usd: Any = None
) -> dict[str, float] | None:
    """per-coin usd versions of the ratio levels. None when M is unknown."""
    m = migration_mcap_usd_now(coin, sol_usd)
    if m is None:
        return None
    return {
        "migration": m,
        "filter_floor": m * float(settings.filter_floor_ratio),
        "buy_floor": m * float(settings.buy_floor_ratio),
        "buy_mid": m * float(settings.buy_mid_ratio),
        "buy_large": m * float(settings.buy_large_ratio),
    }


def handoff_block(
    mcap_usd: Any,
    ratio: float | None,
    coin: dict[str, Any] | None,
    settings: Any,
    sol_usd: Any = None,
) -> str | None:
    """
    reason to drop a popped coin before the agent sees it, or None to hand it over.

    unreadable live mcap drops it. a known price with no migration price on the row
    (old rows, mocks) cant be judged, so it goes through.
    """
    if not _pos(mcap_usd):
        return "market cap is unknown. skipped before the agent saw it."
    if ratio is None:
        return None
    floor = float(settings.filter_floor_ratio)
    if ratio >= floor:
        return None
    lv = usd_levels(coin, settings, sol_usd)
    base = f" (migration ${lv['migration']:,.0f})" if lv else ""
    return (
        f"market cap is ${float(mcap_usd):,.0f}, {ratio * 100:.0f}% of where it migrated{base}. "
        f"under {floor * 100:.0f}%, skipped before the agent saw it."
    )


def buy_block(
    mcap_usd: Any,
    ratio: float | None,
    coin: dict[str, Any] | None,
    settings: Any,
    sol_usd: Any = None,
) -> str | None:
    """reason a buy is refused right now, or None when it can go through."""
    if not _pos(mcap_usd):
        return (
            "market cap is unknown, so the buy could not be checked. "
            "wait and try again, or reject this coin."
        )
    if ratio is None:
        return None
    floor = float(settings.buy_floor_ratio)
    if ratio >= floor:
        return None
    lv = usd_levels(coin, settings, sol_usd)
    floor_txt = f"${lv['buy_floor']:,.0f}" if lv else f"{floor * 100:.0f}% of its migration market cap"
    return (
        f"market cap is ${float(mcap_usd):,.0f}, under the buy floor of {floor_txt}. "
        "too low to buy. reject this coin, or wait if you think market cap will get back above that."
    )


def levels_line(
    coin: dict[str, Any] | None,
    settings: Any,
    sol_usd: Any = None,
    ratio: float | None = None,
) -> str | None:
    """
    searching card line: this coin's buy floor, and the sol size for the current band.

    under the floor, only the floor is shown. None when M is unknown.
    """
    lv = usd_levels(coin, settings, sol_usd)
    if lv is None:
        return None
    note = "you cant buy below the buy floor market cap, your buy amount is set in SOL"
    floor = f"buy floor ${lv['buy_floor']:,.0f}"
    # under the floor a buy cannot go through, so leave the sol amount off
    if ratio is not None and ratio < float(settings.buy_floor_ratio):
        return f"buy_level: {floor} - {note}"
    sol = settings.buy_sol_for_ratio(ratio)
    return f"buy_level: {floor}, buy amount {sol:g} SOL - {note}"


# shown with the live mcap while searching, so an earlier wait reason is easier to recheck
LIVE_BUY_NOTE = (
    "The mcap_usd is the current live value for this look and any values you see "
    "from earlier looks are now out of date."
)


def _floor_compare(
    mcap_usd: Any,
    coin: dict[str, Any] | None,
    settings: Any,
    sol_usd: Any,
    *,
    under: bool,
) -> str:
    """one short result the model can read. no arithmetic left for it to do."""
    lv = usd_levels(coin, settings, sol_usd)
    side = "under" if under else "above"
    if isinstance(mcap_usd, (int, float)) and lv is not None:
        return (
            f"this look's market cap ${float(mcap_usd):,.0f} is {side} "
            f"the buy floor of ${lv['buy_floor']:,.0f}"
        )
    if lv is not None:
        return f"this look's market cap is {side} the buy floor of ${lv['buy_floor']:,.0f}"
    floor = f"{float(settings.buy_floor_ratio) * 100:.0f}% of its migration market cap"
    return f"this look's market cap is {side} the buy floor ({floor})"


def size_line(
    ratio: float | None,
    mcap_usd: Any,
    coin: dict[str, Any] | None,
    settings: Any,
    sol_usd: Any = None,
) -> str | None:
    """live line for each think: whether a buy can go through right now, and the sol size."""
    if ratio is None:
        return None
    if ratio < float(settings.buy_floor_ratio):
        return (
            "a buy will be refused on this look. "
            + _floor_compare(mcap_usd, coin, settings, sol_usd, under=True)
        )
    return (
        f"required_buy_sol: {settings.buy_sol_for_ratio(ratio):g} — "
        "a buy can go through on this look, at this SOL size. "
        + _floor_compare(mcap_usd, coin, settings, sol_usd, under=False)
    )
