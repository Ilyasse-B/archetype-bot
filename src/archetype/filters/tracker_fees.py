"""
solana tracker global fees — the migrate filter gate.

reads risk.fees.total from the token endpoint. birdeye is not used here.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from archetype.config import get_settings

log = logging.getLogger("archetype.tracker_fees")

_TOKEN_URL = "https://data.solanatracker.io/tokens/{mint}"
_TIMEOUT_SEC = 15.0
# a couple retries so one 429 or blip doesnt reject a real coin
_MAX_ATTEMPTS = 3
_RETRY_SLEEP_SEC = 1.0


def fetch_tracker_fees_sol(mint: str) -> float:
    """
    tracker risk.fees.total for this mint, in SOL.

    raises RuntimeError if the key is missing, the call fails, or the
    field is absent. caller should reject the coin.
    """
    key = (get_settings().solana_tracker_api_key or "").strip()
    if not key:
        raise RuntimeError("ARCHETYPE_SOLANA_TRACKER_API_KEY not set")

    last_err = "unknown error"
    for attempt in range(_MAX_ATTEMPTS):
        try:
            resp = httpx.get(
                _TOKEN_URL.format(mint=mint),
                headers={"x-api-key": key, "accept": "application/json"},
                timeout=_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            last_err = f"request failed: {exc}"
            log.warning("tracker fees attempt %s for %s: %s", attempt + 1, mint, last_err)
            time.sleep(_RETRY_SLEEP_SEC)
            continue

        if resp.status_code == 429:
            last_err = "rate limited (429)"
            log.warning("tracker fees 429 for %s — retrying", mint)
            time.sleep(_RETRY_SLEEP_SEC)
            continue

        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}"
            break

        try:
            body: Any = resp.json()
        except Exception as exc:  # noqa: BLE001
            last_err = f"bad json: {exc}"
            break

        risk = body.get("risk") if isinstance(body, dict) else None
        fees = risk.get("fees") if isinstance(risk, dict) else None
        if not isinstance(fees, dict):
            last_err = "risk.fees missing"
            break
        raw = fees.get("total")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            last_err = f"risk.fees.total not a number: {raw!r}"
            break
        return float(raw)

    raise RuntimeError(f"solana tracker fees failed for {mint}: {last_err}")
