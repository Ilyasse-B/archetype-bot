"""
app settings — loads yaml + env vars.

env wins over yaml for secrets / overrides.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# repo root is three levels up from this file: src/archetype/config.py
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "default.yaml"


def _load_yaml(path: Path) -> dict[str, Any]:
    """read yaml if it exists, else empty dict."""
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        return {}
    return data


class Settings(BaseSettings):
    """runtime config for daemon + cli."""

    model_config = SettingsConfigDict(
        env_prefix="ARCHETYPE_",
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # api / daemon
    host: str = "127.0.0.1"
    port: int = 8765
    agent_state: str = "idle"  # idle | searching | locked — stub for now

    # paths
    data_dir: Path = Field(default_factory=lambda: REPO_ROOT / "data")
    active_context_db: Path | None = None
    trading_ledger_db: Path | None = None

    # placeholders for later phases (keys from env)
    helius_api_key: str = ""
    pumpportal_api_key: str = ""
    # solana tracker data api. empty means those lines stay unavailable.
    solana_tracker_api_key: str = ""
    # birdeye key stays loaded. the fee gate now reads solana tracker instead.
    birdeye_api_key: str = ""
    # website tool — urlscans legitimacy + firecrawl page summary
    url_scans_api_key: str = ""
    firecrawl_api_key: str = ""
    # ai question tool — groq key + models. 120b is only a usage-limit backup for 20b.
    groq_api_key: str = ""
    # youtube data api v3. empty means youtube card lines stay off.
    youtube_api_key: str = ""
    ai_model: str = "openai/gpt-oss-20b"
    ai_model_fallback: str = "openai/gpt-oss-120b"

    # local llm (phase 4) — one model, one call at a time
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "llama3.2:3b"
    ollama_timeout_sec: float = 150.0
    # 0 = all but one logical cpu. llama.cpp otherwise sticks to the performance cores.
    ollama_num_thread: int = 0
    # lock loop task — off so the human trade stream keeps the backlog
    agent_loop_enabled: bool = False

    # local = ollama (default). cloud is only selected by the start parameter.
    llm_mode: str = "local"
    # optional override. normally the catalog file holds the base url.
    cloud_base_url: str = ""
    # empty = config/cloud_models.yaml
    cloud_catalog_path: str = ""
    cloud_request_timeout_sec: float = 60.0
    cloud_log_calls: bool = True
    # think chat budget. local stays under the 4096 ollama window.
    chat_prompt_tokens_local: int = 3000
    chat_prompt_tokens_cloud: int = 16000
    # filled from ARCHETYPE_CLOUD_API_KEY. never log this.
    cloud_api_key: str = ""

    # wave B migration feeds (helius parsed streams → launchlab / meteora)
    ingest_launchlab: bool = True
    ingest_meteora_dbc: bool = True

    # thresholds are ratios of the coin's own migration market cap (M), measured the same
    # way as the live price (price_now / migration_price). the prompt and buy path share them.
    # live mcap under filter_floor_ratio * M when the coin is popped = dropped before the agent.
    filter_floor_ratio: float = 0.50
    # the agent can watch a coin under this but cannot buy it.
    buy_floor_ratio: float = 0.65
    buy_mid_ratio: float = 1.20
    buy_large_ratio: float = 1.75
    buy_sol_small: float = 3.0
    buy_sol_mid: float = 5.0
    buy_sol_large: float = 10.0

    # paper fills: price impact from the live reserves is always on. no network fee.
    # the pool fee is not built yet, so this flag only logs a warning for now.
    paper_pool_fee_enabled: bool = False
    # log a warning when one fill moves the pool more than this many percent
    paper_impact_warn_pct: float = 10.0

    def buy_sol_for_ratio(self, ratio: float | None) -> float:
        """sol to spend at this live-mcap / migration-mcap ratio. unknown ratio = smallest size."""
        if ratio is None:
            return float(self.buy_sol_small)
        r = float(ratio)
        if r >= float(self.buy_large_ratio):
            return float(self.buy_sol_large)
        if r >= float(self.buy_mid_ratio):
            return float(self.buy_sol_mid)
        return float(self.buy_sol_small)

    def resolved_active_context_db(self) -> Path:
        """path to the sliding-window context db."""
        if self.active_context_db is not None:
            return self.active_context_db
        return self.data_dir / "active_context.db"

    def resolved_trading_ledger_db(self) -> Path:
        """path to the permanent ledger db."""
        if self.trading_ledger_db is not None:
            return self.trading_ledger_db
        return self.data_dir / "trading_ledger.db"

    @property
    def base_url(self) -> str:
        """localhost fastapi base url for the cli."""
        return f"http://{self.host}:{self.port}"


@lru_cache
def get_settings() -> Settings:
    """
    load default.yaml then overlay env.

    cached so we dont re-read files every call.
    """
    yaml_data = _load_yaml(DEFAULT_CONFIG_PATH)
    # flatten a bit — yaml may nest under keys we care about
    flat: dict[str, Any] = {}
    for key in (
        "host",
        "port",
        "agent_state",
        "data_dir",
        "active_context_db",
        "trading_ledger_db",
        "helius_api_key",
        "pumpportal_api_key",
        "solana_tracker_api_key",
        "birdeye_api_key",
        "url_scans_api_key",
        "firecrawl_api_key",
        "groq_api_key",
        "ai_model",
        "ai_model_fallback",
        "ollama_base_url",
        "ollama_model",
        "ollama_timeout_sec",
        "ollama_num_thread",
        "agent_loop_enabled",
        "llm_mode",
        "cloud_base_url",
        "cloud_catalog_path",
        "cloud_request_timeout_sec",
        "cloud_log_calls",
        "chat_prompt_tokens_local",
        "chat_prompt_tokens_cloud",
        "ingest_launchlab",
        "ingest_meteora_dbc",
        "filter_floor_ratio",
        "buy_floor_ratio",
        "buy_mid_ratio",
        "buy_large_ratio",
        "buy_sol_small",
        "buy_sol_mid",
        "buy_sol_large",
        "paper_pool_fee_enabled",
        "paper_impact_warn_pct",
    ):
        if key in yaml_data:
            flat[key] = yaml_data[key]
    # nested api block support
    api = yaml_data.get("api") or {}
    if isinstance(api, dict):
        if "host" in api:
            flat["host"] = api["host"]
        if "port" in api:
            flat["port"] = api["port"]

    _warn_old_keys(yaml_data)
    return Settings(**flat)


# the usd buy levels were replaced by ratios of each coin's migration mcap
_OLD_USD_KEYS = ("buy_mcap_small_usd", "buy_mcap_mid_usd", "min_buy_mcap_usd")


def _warn_old_keys(yaml_data: dict[str, Any]) -> None:
    """log once if yaml or env still sets the old usd buy levels. they do nothing now."""
    import logging
    import os

    for key in _OLD_USD_KEYS:
        if key in yaml_data or f"ARCHETYPE_{key.upper()}" in os.environ:
            logging.getLogger("archetype.config").warning(
                "%s is no longer used. buy levels are ratios of migration mcap now "
                "(filter_floor_ratio, buy_floor_ratio, buy_mid_ratio, buy_large_ratio)",
                key,
            )
