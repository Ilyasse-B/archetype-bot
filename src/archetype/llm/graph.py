"""
lock-loop state machine.

one tick = one transition, then stop. the daemon (later) calls tick again.
no model call when the backlog is empty.
searching: pop one coin, one decision (reject / hold / buy) and/or tool.
locked: one decision (hold / revise_tpsl / sell) and/or tool. the think is a chat for this coin.
flat bag: one thesis call over the full history, then unlock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from archetype.execution.wallet import get_position
from archetype.llm.choices import decision_format, decision_from_message
from archetype.llm.client import exc_text
from archetype.llm.cloud_errors import CloudUnavailable
from archetype.llm.coin_prompt import assemble_trader_prompt, render_coin_block
from archetype.llm.live_prompt import (
    assemble_messages,
    card_without_buy_level,
    holding_should_call,
    last_tool_called,
    live_history,
)
from archetype.llm.decision import (
    DecisionInvalid,
    ThinkDecision,
    coach_text,
    require_first_rating,
    require_post_vamp_reasoning,
)
from archetype.llm.memory import FocusMemory
from archetype.llm.transcript import flush_transcript, render_thesis, render_think
from archetype.metadata.snapshot import fetch_coin_snapshot
from archetype.backlog.store import update_latest_coin_info
from archetype.tools.dex import dex_text, fetch_dex, merge_dex_links
from archetype.tools.onchain import fetch_onchain_metrics
from archetype.tools.safety import fetch_safety
from archetype.tools.wallets import fetch_wallets, wallets_text
from archetype.tools.ai_ask import ask_ai, pick_ai_urls
from archetype.tools.website import (
    fetch_website,
    pick_website_targets,
    prepare_coin_website,
    showable_website,
    url_gates_pass,
    website_eligible,
)
from archetype.tools.social_context import (
    prepare_coin_socials,
    social_card_lines,
    social_urls_changed,
)
from archetype.tools.x_context import (
    prepare_coin_x,
    x_card_lines,
    x_site_lines,
    x_urls_changed,
)
from archetype.tools.price_change import since_last_line, since_last_peek
from archetype.sizing import (
    LIVE_BUY_NOTE,
    buy_block,
    handoff_block,
    levels_line,
    live_ratio,
    size_line,
)
from archetype.llm.tools_catalog import CALLABLE_TOOLS

log = logging.getLogger("archetype.graph")

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "trader.md"
THESIS_PATH = PROMPT_PATH.with_name("thesis.md")
REJECT_THESIS_PATH = PROMPT_PATH.with_name("thesis_reject.md")

Phase = Literal["idle", "searching", "locked"]
_FREE_ACTIONS = frozenset({"reject", "hold", "buy"})
_LOCKED_ACTIONS = frozenset({"hold", "sell", "revise_tpsl"})
# wall clock from focus start. no buy or reject by then closes the coin.
_SEARCH_LIMIT_SEC = 60.0
# bare wait while searching — watch price without a tool
_PURE_WAIT_SEC = 10.0
# holding checks every 15s. a quiet move inside 5% skips the model until 45s.
_HOLD_WAIT_SEC = 15.0
_SEARCH_TIMEOUT_REASON = "no buy or reject within 60 seconds"
# actions that end the focus — tool would have no next think
_TERMINAL_ACTIONS = frozenset({"reject", "sell"})

# state keys wiped whenever focus changes, so a new coin starts unrated
_RATING_RESET: dict[str, Any] = {"rating": None, "rating_history": []}


class LoopState(TypedDict, total=False):
    """serializable loop state. deps live on the runtime, not in here."""

    phase: Phase
    mint: str | None
    coin: dict[str, Any] | None
    backlog_id: int | None
    round_id: int | None
    steps: int
    route: str
    last_action: str | None
    last_narrative: str | None
    last_error: str | None
    pending_decision: dict[str, Any] | None
    # previous think's market cap, so the next packet can say how it moved
    last_peek_mcap: float | None
    last_peek_at: float | None
    # live sol price from the last peek, for the buy size ratio
    last_peek_price_sol: float | None
    last_peek_sol_usd: float | None
    # the agent's own 0..1 rating of this coin. none until its first reply lands.
    rating: float | None
    # every rating it gave this focus: step / rating / reasoning / action / tool
    rating_history: list[dict[str, Any]]
    # what the last prompt already told the model, so the next one can skip it
    told_phase: str | None
    told_flat: bool | None
    told_summary_empty: bool | None
    # highest event id already shown in this coin's chat
    chat_event_id: int | None
    # one focus on one mint. training files are named after this.
    session_id: str | None
    # wall clock when searching started
    search_started_at: float | None
    # last time the model was actually called on this coin
    last_model_at: float | None
    # agent / search_timeout / timeout / system / handoff / human
    reject_kind: str | None


@dataclass
class LoopDeps:
    """what a tick is allowed to touch."""

    chat: Any
    tools: Any
    memory: FocusMemory
    prompt: str
    # tests swap this so we don't need a live position row
    position_open: Callable[[str], bool] | None = None
    # live lines for migrations --follow. None in tests.
    emit: Callable[..., None] | None = None
    # buy size from live price / migration price. None keeps whatever the model sent.
    buy_sol: Callable[[float | None], float] | None = None
    thesis_prompt: str = ""
    # set when take-profit or stop-loss sells the coin mid-think,
    # or when a locked vamp alert cancels the in-flight call
    abort: asyncio.Event | None = None
    # "tpsl" → close/thesis; "vamp" → rethink with bag still open
    abort_reason: str | None = None
    # in-memory vamp backlog owned by AgentLoop (optional in tests)
    vamp: Any | None = None
    # mid-tick focus mirror so the filter thread sees searching/locked immediately
    focus_hook: Callable[[str, str | None, dict[str, Any] | None], None] | None = None
    # one-think tool cooldown — omitted from next catalogue + grammar
    suppress_tool: str | None = None
    # ai tool stays out of the catalogue until this many other tool calls have run
    ai_cooldown: int = 0
    # bare wait/hold pacing override (seconds); AgentLoop reads then clears
    next_delay_sec: float | None = None
    # cloud quota gone or the key failed. no new model calls.
    cloud_halt: bool = False
    # local or cloud. coin records and post-watches are cloud only.
    llm_mode: str = "local"
    run_id: str = ""
    data_dir: Path | None = None
    # post-trade watcher. none in tests that do not care.
    watches: Any = None
    # accepted cloud calls for the coin currently in focus
    session_calls: list[dict[str, Any]] = field(default_factory=list)
    session_model: str = ""


# after an ai call, the agent has to run this many other tools before ai is back
AI_COOLDOWN_CALLS = 2


def _fmt_num(val: float) -> str:
    if float(val).is_integer():
        return str(int(val))
    return str(val)


def load_system_prompt(settings: Any | None = None) -> str:
    """
    trader.md template with {{COIN}} / phase markers still in place.

    coin + phase are filled per think via assemble_trader_prompt.
    """
    raw = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if settings is None:
        from archetype.config import get_settings

        settings = get_settings()
    # keep legacy placeholders working if someone re-adds buy-size text
    repl = {
        "{{BUY_SOL_SMALL}}": _fmt_num(settings.buy_sol_small),
        "{{BUY_SOL_MID}}": _fmt_num(settings.buy_sol_mid),
        "{{BUY_SOL_LARGE}}": _fmt_num(settings.buy_sol_large),
    }
    for token, val in repl.items():
        raw = raw.replace(token, val)
    return raw


def prompt_for_phase(
    prompt: str,
    phase: str,
    *,
    coin_block: str = "",
    allowed_tools: list[str] | tuple[str, ...] | None = None,
) -> str:
    """inject this coin's fields, tools catalogue, and phase actions."""
    return assemble_trader_prompt(
        prompt,
        phase=phase,
        coin_block=coin_block,
        allowed_tools=allowed_tools,
    )


def _allowed_tools(
    deps: LoopDeps,
    coin: dict[str, Any] | None = None,
) -> list[str]:
    """callable tools minus one-think suppress, ai cooldown, and coin-gated website."""
    skip = (deps.suppress_tool or "").strip()
    out = [t for t in CALLABLE_TOOLS if t != skip]
    # ai is still cooling down — just leave it out, no note to the agent
    if deps.ai_cooldown > 0:
        out = [t for t in out if t != "ai"]
    if "website" in out and not website_eligible(coin):
        out = [t for t in out if t != "website"]
    return out


async def _prepare_focus_website(
    deps: LoopDeps,
    mint: str,
    coin: dict[str, Any],
) -> dict[str, Any]:
    """
    expand redirects + gate before the agent sees the coin card.

    short timeout so a hung shortener doesnt stall focus.
    """
    if not isinstance(coin, dict):
        return {}
    if not str(coin.get("website") or "").strip() and coin.get("website_resolved"):
        return coin
    try:
        prepared = await asyncio.to_thread(prepare_coin_website, coin)
    except Exception as exc:  # noqa: BLE001
        log.warning("website prepare failed %s: %s", mint[:8] if mint else "?", exc)
        prepared = dict(coin)
        prepared["website_resolved"] = True
        # metadata website gate only — x_sites can still unlock the tool
        prepared["website_gate_ok"] = url_gates_pass(
            str(prepared.get("website") or ""), prepared
        )
    ledger = getattr(deps.tools, "ledger_path", None)
    if ledger is not None and mint:
        try:
            update_latest_coin_info(ledger, mint, prepared)
        except Exception:  # noqa: BLE001
            log.debug("website prepare persist failed", exc_info=True)
    return prepared


async def _prepare_focus_x(
    deps: LoopDeps,
    mint: str,
    coin: dict[str, Any],
) -> dict[str, Any]:
    """
    pull linked tweet / profile onto the coin before first think.

    omit-on-failure — hung fxtwitter shouldnt stall focus forever.
    """
    if not isinstance(coin, dict):
        return {}
    ledger = getattr(deps.tools, "ledger_path", None)
    try:
        prepared = await asyncio.to_thread(
            prepare_coin_x,
            coin,
            ledger_path=ledger,
            timeout=20.0,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("x prepare failed %s: %s", mint[:8] if mint else "?", exc)
        prepared = dict(coin)
        prepared["x_prepared"] = True
    if ledger is not None and mint:
        try:
            update_latest_coin_info(ledger, mint, prepared)
        except Exception:  # noqa: BLE001
            log.debug("x prepare persist failed", exc_info=True)
    return prepared


async def _prepare_focus_socials(
    deps: LoopDeps,
    mint: str,
    coin: dict[str, Any],
) -> dict[str, Any]:
    """
    pull linked youtube / tiktok / instagram text onto the coin before first think.

    a miss leaves those lines off. a hung read should not stall focus forever.
    """
    if not isinstance(coin, dict):
        return {}
    ledger = getattr(deps.tools, "ledger_path", None)
    try:
        prepared = await asyncio.to_thread(
            prepare_coin_socials,
            coin,
            ledger_path=ledger,
            timeout=12.0,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("social prepare failed %s: %s", mint[:8] if mint else "?", exc)
        prepared = dict(coin)
        prepared["social_prepared"] = True
    if ledger is not None and mint:
        try:
            update_latest_coin_info(ledger, mint, prepared)
        except Exception:  # noqa: BLE001
            log.debug("social prepare persist failed", exc_info=True)
    return prepared


def _rewrite_opening_website(deps: LoopDeps, mint: str, coin: dict[str, Any]) -> None:
    """after dex fills a website mid-focus, patch socials/website on the opening."""
    if not mint:
        return
    try:
        window = deps.memory.prompt_window(mint)
        opening = (getattr(window, "opening", None) or "").strip()
    except Exception:  # noqa: BLE001
        return
    if not opening:
        return

    # leave site: lines alone — x rewrite owns those
    base = [
        ln
        for ln in opening.splitlines()
        if not ln.startswith("socials:") and not ln.startswith("website:")
    ]
    socials = coin.get("socials_present") or []
    shown: list[str] = []
    if isinstance(socials, list):
        shown = [str(s) for s in socials]
        # socials name list: hide website when the metadata url is gated out
        if not showable_website(coin):
            shown = [s for s in shown if s != "website"]
    site = showable_website(coin)
    insert: list[str] = []
    if shown:
        insert.append(f"socials: {', '.join(shown)}")
    if site:
        insert.append(f"website: {site} - project website")

    out: list[str] = []
    placed = False
    for ln in base:
        out.append(ln)
        if not placed and ln.startswith("symbol:") and insert:
            out.extend(insert)
            placed = True
    if not placed and insert:
        out = insert + out

    try:
        deps.memory.set_opening(mint, "\n".join(out))
    except Exception:  # noqa: BLE001
        log.debug("opening website rewrite failed", exc_info=True)


def _rewrite_opening_x(deps: LoopDeps, mint: str, coin: dict[str, Any]) -> None:
    """after x prepare / dex x fill, patch tweet + site lines on the opening."""
    if not mint:
        return
    try:
        window = deps.memory.prompt_window(mint)
        opening = (getattr(window, "opening", None) or "").strip()
    except Exception:  # noqa: BLE001
        return
    if not opening:
        return

    drop_prefixes = (
        "tweet:",
        "tweet_chain:",
        "x_name:",
        "x_handle:",
        "x_profile:",
        "site:",
    )
    base = [
        ln
        for ln in opening.splitlines()
        if not any(ln.startswith(p) for p in drop_prefixes)
    ]
    insert = list(x_site_lines(coin)) + list(x_card_lines(coin))

    # park after website: / socials: / symbol: (first match in that priority)
    anchor = "symbol:"
    for key in ("website:", "socials:", "symbol:"):
        if any(ln.startswith(key) for ln in base):
            anchor = key
            break

    out: list[str] = []
    placed = False
    for ln in base:
        out.append(ln)
        if not placed and ln.startswith(anchor) and insert:
            out.extend(insert)
            placed = True
    if not placed and insert:
        out.extend(insert)

    try:
        deps.memory.set_opening(mint, "\n".join(out))
    except Exception:  # noqa: BLE001
        log.debug("opening x rewrite failed", exc_info=True)


def _rewrite_opening_socials(deps: LoopDeps, mint: str, coin: dict[str, Any]) -> None:
    """after a dex fill, patch youtube / tiktok / instagram lines on the opening."""
    if not mint:
        return
    try:
        window = deps.memory.prompt_window(mint)
        opening = (getattr(window, "opening", None) or "").strip()
    except Exception:  # noqa: BLE001
        return
    if not opening:
        return

    prefixes = ("yt_", "tt_", "ig_")
    base = [
        ln
        for ln in opening.splitlines()
        if not any(ln.startswith(p) for p in prefixes)
    ]
    insert = list(social_card_lines(coin))

    # park after the last x / site line, else after website / socials / symbol
    anchor_prefixes = (
        "x_profile:",
        "x_handle:",
        "x_name:",
        "tweet:",
        "tweet_chain:",
        "site:",
        "website:",
        "socials:",
        "symbol:",
    )
    anchor_at = -1
    for i, ln in enumerate(base):
        if any(ln.startswith(p) for p in anchor_prefixes):
            anchor_at = i

    out: list[str] = []
    placed = False
    for i, ln in enumerate(base):
        out.append(ln)
        if not placed and i == anchor_at and insert:
            out.extend(insert)
            placed = True
    if not placed and insert:
        out.extend(insert)

    try:
        deps.memory.set_opening(mint, "\n".join(out))
    except Exception:  # noqa: BLE001
        log.debug("opening social rewrite failed", exc_info=True)


def _label_action(action: str | None, phase: str) -> str:
    """before a buy, say wait. hold is only once the coin is owned."""
    if not action:
        return "tool"
    if action == "hold" and phase != "locked":
        return "wait"
    return action


def load_thesis_prompt() -> str:
    """close-out after a buy that actually filled. take-profit, stop-loss, or a sell."""
    return THESIS_PATH.read_text(encoding="utf-8").strip()


def load_reject_thesis_prompt() -> str:
    """close-out after a reject. no trade happened."""
    return REJECT_THESIS_PATH.read_text(encoding="utf-8").strip()


async def _system_skip(
    deps: LoopDeps,
    state: LoopState,
    mint: str,
    reason: str,
    *,
    steps: int | None = None,
) -> LoopState:
    """
    drop the coin because the model could not be called.

    writes a system row, not an agent reject, and closes without a thesis.
    """
    log.info("SYSTEM SKIP %s — %s", mint, reason)
    rated_rating = state.get("rating")
    try:
        await deps.tools.call(
            "reject",
            mint=mint,
            reasoning=reason,
            rating=rated_rating,
            rating_reasoning=None,
            decision="system",
            **_reject_fields(deps, state, mint, "system"),
        )
    except Exception as exc:  # noqa: BLE001
        log.info("SYSTEM SKIP not stored %s %s", mint, exc_text(exc))
    deps.memory.append_event(
        mint,
        "decision",
        {
            "action": "system_reject",
            "reasoning": reason,
            "narrative": None,
            "narrative_updated": False,
        },
    )
    _emit(deps, "error", mint=mint, error=reason)
    return {
        "steps": int(steps if steps is not None else state.get("steps") or 0),
        "last_action": "system_reject",
        "last_error": reason,
        "route": "close",
    }


def _queue_reject(
    deps: LoopDeps,
    mint: str,
    steps: int,
    reason: str,
    *,
    reject_kind: str = "search_timeout",
) -> LoopState:
    """skip the model and reject. used when the search window has ended."""
    log.info("SEARCH TIMEOUT %s — %s", mint, reason)
    deps.memory.append_event(
        mint,
        "decision",
        {
            "action": "reject",
            "reasoning": reason,
            "narrative": None,
            "narrative_updated": False,
        },
    )
    decision = ThinkDecision(action="reject", reasoning=reason, narrative="")
    return {
        "steps": steps,
        "pending_decision": decision.model_dump(),
        "last_error": reason,
        "reject_kind": reject_kind,
        "route": "apply",
    }


def _search_expired(state: LoopState) -> bool:
    """true when searching has already used the 60 second window."""
    started = state.get("search_started_at")
    if not isinstance(started, (int, float)):
        return False
    return (time.time() - float(started)) >= _SEARCH_LIMIT_SEC


def _close_reason(state: LoopState) -> str | None:
    """fact line for the thesis prompt. none on a normal trade close."""
    kind = state.get("reject_kind")
    if kind == "search_timeout":
        return "the search window ended without a buy or a reject"
    if state.get("last_action") in ("reject", "system_reject"):
        return "the model rejected the coin" if kind == "agent" else (kind or "reject")
    return None


def _arm_chat(
    deps: LoopDeps,
    state: LoopState,
    mint: str,
    step: int,
    phase: str,
) -> Any:
    """put session fields on the chat so the cloud log can name this call."""
    chat = deps.chat
    if hasattr(chat, "mint"):
        chat.mint = mint
    if hasattr(chat, "session_id"):
        chat.run_id = deps.run_id or None
        chat.session_id = state.get("session_id")
        chat.step = step
        chat.phase = phase
        chat.round_id = state.get("round_id")
    pool = getattr(chat, "pool", None)
    if pool is not None and hasattr(pool, "current_id"):
        current = pool.current_id()
        if current:
            deps.session_model = current
    return chat


def _note_parse(chat: Any, result: str, error: str = "") -> None:
    """cloud chats record whether the reply was accepted. local chats ignore this."""
    note = getattr(chat, "note_parse", None)
    if not callable(note):
        return
    try:
        note(result, error)
    except Exception:  # noqa: BLE001
        log.info("parse mark failed", exc_info=True)


def _remember_call(
    deps: LoopDeps,
    kind: str,
    step: int,
    phase: str,
    messages: list[dict[str, str]],
    reply: str,
) -> None:
    """keep an accepted cloud call for the coin record."""
    if deps.llm_mode != "cloud" or not reply:
        return
    deps.session_calls.append(
        {
            "kind": kind,
            "step": step,
            "phase": phase,
            "messages": list(messages) + [{"role": "assistant", "content": reply}],
        }
    )


def _tools_used(history: list[Any]) -> list[str]:
    """tool names from the focus history, first seen first."""
    names: list[str] = []
    for ev in history:
        payload = ev.payload if isinstance(getattr(ev, "payload", None), dict) else {}
        tool = payload.get("tool")
        if isinstance(tool, str) and tool and tool not in names:
            names.append(tool)
        kind = getattr(ev, "kind", "")
        if kind in ("metrics", "safety", "dex", "wallets", "website", "ai") and kind not in names:
            names.append(kind)
    return names


def _reject_fields(
    deps: LoopDeps,
    state: LoopState,
    mint: str,
    kind: str,
) -> dict[str, Any]:
    """extra reject columns. missing bits stay null."""
    del kind
    coin = state.get("coin") if isinstance(state.get("coin"), dict) else {}
    history = []
    try:
        history = deps.memory.history_for_thesis(mint) if mint else []
    except Exception:  # noqa: BLE001
        history = []
    mcap = state.get("last_peek_mcap")
    return {
        "coin_name": coin.get("name") or None,
        "coin_symbol": coin.get("symbol") or None,
        "model": deps.session_model or None,
        "provider": "openai_compatible" if deps.llm_mode == "cloud" else "ollama",
        "run_id": deps.run_id or None,
        "session_id": state.get("session_id"),
        "mcap_usd": float(mcap) if isinstance(mcap, (int, float)) else None,
        "rating_history": json.dumps(state.get("rating_history") or []),
        "narrative": state.get("last_narrative"),
        "tools_used": json.dumps(_tools_used(history)),
        "search_started_at": state.get("search_started_at"),
    }


def _stamp_buy(deps: LoopDeps, state: LoopState, round_id: int) -> None:
    """production fields known at the buy."""
    from archetype.execution.ledger import stamp_round

    try:
        stamp_round(
            deps.memory.ledger_path,
            round_id,
            model=deps.session_model or None,
            provider="openai_compatible" if deps.llm_mode == "cloud" else "ollama",
            run_id=deps.run_id or None,
            session_id=state.get("session_id"),
            looks_before_buy=int(state.get("steps") or 0),
            search_started_at=state.get("search_started_at"),
            bought_at=time.time(),
            narrative=state.get("last_narrative"),
        )
    except Exception:  # noqa: BLE001
        log.info("buy stamp failed round=%s", round_id, exc_info=True)


def _stamp_close(
    deps: LoopDeps,
    state: LoopState,
    round_id: int,
    history: list[Any],
) -> None:
    """production fields known when the trade closes."""
    from archetype.execution.ledger import stamp_round

    rated = [h for h in (state.get("rating_history") or []) if h.get("rating") is not None]
    try:
        stamp_round(
            deps.memory.ledger_path,
            round_id,
            rating_reasoning_initial=(rated[0].get("reasoning") if rated else None),
            rating_reasoning_final=(rated[-1].get("reasoning") if rated else None),
            narrative=state.get("last_narrative"),
            tools_used=json.dumps(_tools_used(history)),
            model=deps.session_model or None,
            session_id=state.get("session_id"),
            run_id=deps.run_id or None,
        )
    except Exception:  # noqa: BLE001
        log.info("close stamp failed round=%s", round_id, exc_info=True)


async def _write_cloud_session(
    deps: LoopDeps,
    state: LoopState,
    mint: str,
    rejected: bool,
    rid: int | None,
) -> None:
    """write the coin record, then start a watch when this close is one we follow."""
    if deps.llm_mode != "cloud":
        return
    session_id = str(state.get("session_id") or "")
    if not session_id or not deps.session_calls:
        return
    from archetype.agent.store import latest_reject
    from archetype.training.session import reject_outcome, trade_outcome, write_coin_record

    data_dir = deps.data_dir or deps.memory.ledger_path.parent
    if rejected:
        kind = str(state.get("reject_kind") or "agent")
        outcome = reject_outcome(deps.memory.ledger_path, mint, kind)
    elif rid is not None:
        outcome = trade_outcome(deps.memory.ledger_path, int(rid))
    else:
        outcome = {"kind": "closed"}
    write_coin_record(
        data_dir,
        mint=mint,
        session_id=session_id,
        model=deps.session_model,
        outcome=outcome,
        calls=list(deps.session_calls),
    )
    watch_kind = None
    reject_id = None
    if not rejected and rid is not None:
        watch_kind = "post_trade"
    elif rejected and state.get("reject_kind") == "agent":
        watch_kind = "post_reject"
    elif rejected and state.get("reject_kind") == "search_timeout":
        watch_kind = "post_timeout"
    if watch_kind is None or deps.watches is None:
        deps.session_calls = []
        return
    if rejected:
        row = latest_reject(deps.memory.ledger_path, mint) or {}
        reject_id = row.get("id")
        entry = row.get("mcap_usd") or state.get("last_peek_mcap")
        peak = entry
        trough = entry
    else:
        facts = deps.memory.round_row(int(rid)) if rid is not None else {}
        facts = facts or {}
        entry = facts.get("entry_fdv_usd")
        peak = entry
        trough = entry
        # seed from the in-trade high / low so the watch continues that path
        gain = facts.get("peak_gain_pct")
        draw = facts.get("max_drawdown_pct")
        if isinstance(entry, (int, float)) and isinstance(gain, (int, float)):
            peak = float(entry) * (1.0 + float(gain) / 100.0)
        if isinstance(entry, (int, float)) and isinstance(draw, (int, float)):
            trough = float(entry) * (1.0 + float(draw) / 100.0)
    coin = state.get("coin") if isinstance(state.get("coin"), dict) else {}
    try:
        await deps.watches.begin(
            {
                "session_id": session_id,
                "mint": mint,
                "kind": watch_kind,
                "round_id": rid,
                "reject_id": reject_id,
                "entry_mcap_usd": entry,
                "peak_mcap_usd": peak,
                "trough_mcap_usd": trough,
                "migration_price_sol": coin.get("migration_price_sol"),
                "pool": coin.get("pool_address") or coin.get("pool"),
                "name": coin.get("name"),
                "symbol": coin.get("symbol"),
            }
        )
    except Exception:  # noqa: BLE001
        log.info("watch not started %s", mint, exc_info=True)
    deps.session_calls = []


def _timed_out(exc: BaseException) -> bool:
    """read timeouts and httpx timeouts. a bad json reply is not one of these."""
    if "timeout" in type(exc).__name__.lower():
        return True
    text = exc_text(exc).lower()
    return "timeout" in text or "timed out" in text


def _pool_pubkey(coin: dict[str, Any]) -> str | None:
    """backlog pool_address is the pumpswap pool. the word pump-amm is not."""
    raw = coin.get("pool_address") or ""
    if isinstance(raw, str) and len(raw) >= 32:
        return raw
    return None


async def _arm_price_watch(deps: LoopDeps, mint: str, coin: dict[str, Any]) -> None:
    """open the vault socket once for this focus. peek and tp/sl read it."""
    live = getattr(deps.tools, "live", None)
    if live is None or not mint:
        return
    held = getattr(deps.tools, "price_mint", None)
    if held == mint:
        return
    if held:
        await _stop_price_watch(deps, held)
    try:
        await live.acquire(
            mint,
            pool=_pool_pubkey(coin),
            name=coin.get("name") or None,
            symbol=coin.get("symbol") or None,
        )
        deps.tools.price_mint = mint
    except Exception as exc:  # noqa: BLE001
        log.info("price watch not armed %s %s", mint, exc)


async def _stop_price_watch(deps: LoopDeps, mint: str) -> None:
    """drop our ref when we leave the coin. tp/sl keeps its own."""
    live = getattr(deps.tools, "live", None)
    if live is None or not mint:
        return
    if getattr(deps.tools, "price_mint", None) != mint:
        return
    deps.tools.price_mint = None
    try:
        await live.release(mint)
    except Exception as exc:  # noqa: BLE001
        log.info("price watch stop failed %s %s", mint, exc)


def _with_peek(update: dict[str, Any], peek_state: dict[str, Any]) -> dict[str, Any]:
    """keep the last peek on every return so the next think can diff it."""
    if not peek_state:
        return update
    return {**peek_state, **update}


def _clear_abort(deps: LoopDeps) -> None:
    """clear the cancel flag + reason for the next think."""
    deps.abort_reason = None
    if deps.abort is not None and deps.abort.is_set():
        deps.abort.clear()


def _abort_is(deps: LoopDeps, reason: str) -> bool:
    """true when the cancel flag is set for this reason."""
    return (
        deps.abort is not None
        and deps.abort.is_set()
        and (deps.abort_reason or "tpsl") == reason
    )


def _bag_flat(deps: LoopDeps, phase: str, mint: str) -> bool:
    """true when take-profit or stop-loss already sold this coin."""
    if phase != "locked" or not mint:
        return False
    # vamp interrupt cancels the think but the bag is still open
    if _abort_is(deps, "vamp"):
        return False
    if deps.abort is not None and deps.abort.is_set():
        return True
    return not _is_open(deps, mint)


def _clear_vamp(deps: LoopDeps) -> None:
    """drop the in-memory vamp backlog when focus ends or rejects."""
    buf = deps.vamp
    if buf is None:
        return
    try:
        buf.clear()
    except Exception:  # noqa: BLE001
        log.debug("vamp clear failed", exc_info=True)


def _clear_tool_focus(deps: LoopDeps) -> None:
    """drop tool cooldown + wait pacing when focus ends."""
    deps.suppress_tool = None
    deps.ai_cooldown = 0
    deps.next_delay_sec = None


def _vamp_set_focus(deps: LoopDeps, mint: str | None) -> None:
    """tie / retarget the vamp buffer to this focus mint."""
    buf = deps.vamp
    if buf is None:
        return
    try:
        buf.set_focus(mint)
    except Exception:  # noqa: BLE001
        log.debug("vamp set_focus failed", exc_info=True)


def _publish_focus(
    deps: LoopDeps,
    phase: str,
    mint: str | None,
    coin: dict[str, Any] | None = None,
) -> None:
    """tell AgentLoop the live focus (filter hook reads this mid-tick)."""
    hook = deps.focus_hook
    if hook is None:
        return
    try:
        hook(phase, mint, coin)
    except Exception:  # noqa: BLE001
        log.debug("focus_hook failed", exc_info=True)


def _flush_vamp_events(deps: LoopDeps, focus_mint: str) -> None:
    """on buy: push buffered vamp hits into focus memory + live feed."""
    buf = deps.vamp
    if buf is None or not focus_mint:
        return
    try:
        from archetype.tools.vamp import format_vamp_alert

        hits = buf.flush()
    except Exception:  # noqa: BLE001
        log.warning("vamp flush failed", exc_info=True)
        return
    # stay inside the last-5 events window — keep newest / highest-signal first
    # flush() already returns newest-first; trim to 3 so buy/safety still fit
    for hit in hits[:3]:
        try:
            # flush runs on buy → already holding
            text = format_vamp_alert(hit, holding=True, explain=True)
            payload = hit.to_payload(text=text)
            deps.memory.append_event(focus_mint, "vamp", payload)
            buf.note_presented(hit.mint)
            _emit(
                deps,
                "vamp",
                mint=hit.mint,
                name=hit.name or "",
                symbol=hit.symbol or "",
                text=text,
                matched_on=list(hit.matched_on),
                why=hit.why,
                focus_mint=focus_mint,
            )
            log.info(
                "VAMP flushed → focus %s cand=%s on=%s",
                focus_mint[:8],
                hit.mint[:8],
                ",".join(hit.matched_on),
            )
        except Exception:  # noqa: BLE001
            log.warning("vamp flush event failed", exc_info=True)


def _dismiss_seen_vamps(deps: LoopDeps, focus_mint: str) -> None:
    """
    agent kept the focus after a vamp alert → drop those mints from
    the migration backlog so we dont feed a weaker copy next.
    """
    if not focus_mint:
        return
    buf = deps.vamp
    mints: list[str] = []
    if buf is not None:
        try:
            mints = list(buf.take_presented())
        except Exception:  # noqa: BLE001
            log.debug("vamp take_presented failed", exc_info=True)
    if not mints:
        # fallback: anything still in the recent events window
        try:
            window = deps.memory.prompt_window(focus_mint)
            for ev in window.events:
                if getattr(ev, "kind", "") != "vamp":
                    continue
                payload = getattr(ev, "payload", None) or {}
                if isinstance(payload, dict):
                    vm = str(payload.get("mint") or "").strip()
                    if vm:
                        mints.append(vm)
        except Exception:  # noqa: BLE001
            log.debug("vamp dismiss window scan failed", exc_info=True)
    if not mints:
        return
    try:
        from archetype.backlog.store import drop_pending_mints

        n = drop_pending_mints(deps.memory.ledger_path, mints)
        log.info(
            "VAMP dismissed from migration backlog focus=%s dropped=%s mints=%s",
            focus_mint[:8],
            n,
            ",".join(m[:8] for m in mints),
        )
    except Exception:  # noqa: BLE001
        log.warning("vamp dismiss failed", exc_info=True)


async def _call_model(chat: Any, messages: list[dict[str, str]], abort: asyncio.Event | None):
    """
    one model call. if the bag goes flat mid-call, cancel it.

    returns (message, aborted).
    """
    task = asyncio.create_task(chat.ainvoke(messages))
    if abort is None:
        return await task, False
    stop = asyncio.create_task(abort.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        stop.cancel()
        raise
    if abort.is_set():
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        stop.cancel()
        return None, True
    stop.cancel()
    return task.result(), False


def _emit(deps: LoopDeps, kind: str, **fields: Any) -> None:
    """push a live line. a bad subscriber must not kill the trade."""
    fn = deps.emit
    if fn is None:
        return
    try:
        fn(kind, **fields)
    except Exception:  # noqa: BLE001
        log.debug("agent feed emit failed", exc_info=True)


def _remember_chat(
    deps: LoopDeps,
    mint: str,
    messages: list[dict[str, str]],
    reply: str,
) -> None:
    """keep the look and the reply. the next think sends them back."""
    if not mint or not reply:
        return
    user = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            user = str(msg.get("content") or "")
            break
    try:
        if user:
            deps.memory.add_chat(mint, "user", user)
        deps.memory.add_chat(mint, "assistant", reply)
    except Exception:  # noqa: BLE001
        log.info("chat turn not stored %s", mint, exc_info=True)


def _save_think(
    deps: LoopDeps,
    mint: str,
    messages: list[dict[str, str]],
    reply: str | None,
    *,
    error: str | None = None,
) -> None:
    """keep this call. the file is written when we leave the coin."""
    if not mint:
        return
    try:
        n = len(deps.memory.turns(mint)) + 1
        deps.memory.add_turn(
            mint, render_think(n, messages, reply, error=error)
        )
    except Exception:  # noqa: BLE001
        log.info("transcript think not stored %s", mint, exc_info=True)


def _flush_transcript(deps: LoopDeps, mint: str, symbol: str, reason: str) -> None:
    """append the saved chat to transcripts/<mint>.txt. misses stay in the log."""
    if not mint:
        return
    try:
        flush_transcript(deps.memory, mint, symbol, reason)
    except Exception:  # noqa: BLE001
        log.info("transcript not written %s", mint, exc_info=True)


def _required_sol(
    deps: LoopDeps, state: LoopState, price_sol: float | None = None
) -> float | None:
    """sol a buy would be right now. size steps on live price / migration price."""
    if deps.buy_sol is None:
        return None
    if price_sol is None:
        price_sol = state.get("last_peek_price_sol")
    ratio = live_ratio(price_sol, state.get("coin"))
    try:
        return float(deps.buy_sol(ratio))
    except (TypeError, ValueError):
        return None


def _settings(deps: LoopDeps | None = None) -> Any:
    """settings for the floors. tests can hang their own on deps.settings."""
    custom = getattr(deps, "settings", None) if deps is not None else None
    if custom is not None:
        return custom
    from archetype.config import get_settings

    return get_settings()


def fresh_state() -> LoopState:
    """idle, nothing focused."""
    return {"phase": "idle", "steps": 0, "mint": None}


class LockLoop:
    """compiled graph. tick() once, keep the returned state, tick again later."""

    def __init__(self, deps: LoopDeps) -> None:
        self.deps = deps
        self.graph = _build()

    async def tick(self, state: LoopState | None = None) -> LoopState:
        """run one transition. does not wait or loop inside."""
        current = dict(state or fresh_state())
        out = await self.graph.ainvoke(current, context=self.deps)
        return out  # type: ignore[return-value]


def _build():
    g = StateGraph(LoopState, context_schema=LoopDeps)
    g.add_node("ingress", _ingress)
    g.add_node("pop", _pop)
    g.add_node("think", _think)
    g.add_node("apply", _apply)
    g.add_node("release", _release)
    g.add_node("close", _close)
    g.add_edge(START, "ingress")
    g.add_conditional_edges(
        "ingress",
        _route,
        {"pop": "pop", "think": "think", "close": "close", "stop": END},
    )
    g.add_conditional_edges(
        "pop",
        _route,
        {"think": "think", "stop": END},
    )
    g.add_conditional_edges(
        "think",
        _route,
        {"apply": "apply", "close": "close", "stop": END},
    )
    g.add_conditional_edges(
        "apply",
        _route,
        {"release": "release", "close": "close", "stop": END},
    )
    g.add_edge("release", END)
    g.add_edge("close", END)
    return g.compile()


def _route(state: LoopState) -> str:
    return state.get("route") or "stop"


async def _ingress(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    phase = state.get("phase") or "idle"
    mint = (state.get("mint") or "").strip()
    if phase == "locked" and mint:
        if _is_open(runtime.context, mint):
            # cloud is down. leave the bag to tp/sl, do not ask the model.
            if runtime.context.cloud_halt:
                return {"route": "stop"}
            return {"route": "think"}
        log.info("FLAT %s — position gone, writing thesis", mint)
        return {"route": "close"}
    if phase == "searching" and mint:
        if runtime.context.cloud_halt:
            return await _system_skip(
                runtime.context,
                state,
                mint,
                "system reject: could not call the llm",
            )
        return {"route": "think"}
    if runtime.context.cloud_halt:
        return {"route": "stop"}
    return {"route": "pop"}


async def _pop(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    deps = runtime.context
    # clear focus so next_candidate is allowed
    deps.tools.set_focus("free", None)
    _clear_abort(deps)
    _clear_vamp(deps)
    _clear_tool_focus(deps)
    _vamp_set_focus(deps, None)
    _publish_focus(deps, "idle", None, None)
    result = await deps.tools.call("next_candidate")
    item = (result or {}).get("item") if isinstance(result, dict) else None
    if not item:
        log.debug("idle — backlog empty")
        return {
            "phase": "idle",
            "mint": None,
            "coin": None,
            "backlog_id": None,
            "round_id": None,
            "route": "stop",
            "last_action": None,
            **_RATING_RESET,
        }
    mint = str(item.get("mint") or "").strip()
    if not mint:
        return {
            "phase": "idle",
            "route": "stop",
            "last_error": "backlog item had no mint",
            **_RATING_RESET,
        }
    coin = item.get("coin_info") or {}
    if not isinstance(coin, dict):
        coin = {}
    # backlog mcap is from migrate time. price often dies while it waits.
    # one read now, and if it is under the floor the agent never sees it.
    peeked = await deps.tools.call("peek_price", mint=mint)
    live_mcap = None
    live_price = None
    live_sol_usd = None
    if isinstance(peeked, dict) and peeked.get("ok"):
        live_mcap = peeked.get("fdv_usd")
        live_price = peeked.get("price_sol")
        live_sol_usd = peeked.get("sol_usd")
    skip = handoff_block(
        live_mcap,
        live_ratio(live_price, coin),
        coin,
        _settings(deps),
        live_sol_usd,
    )
    if skip:
        log.info("SKIP LOW MCAP %s %s", mint, skip)
        await deps.tools.call(
            "reject",
            mint=mint,
            reasoning=skip,
            reject_kind="handoff",
            coin_name=coin.get("name") or None,
            coin_symbol=coin.get("symbol") or None,
            mcap_usd=float(live_mcap) if isinstance(live_mcap, (int, float)) else None,
            run_id=deps.run_id or None,
        )
        _emit(
            deps,
            "reject",
            mint=mint,
            name=coin.get("name") or "",
            reasoning=skip,
        )
        deps.tools.set_focus("free", None)
        _clear_vamp(deps)
        _clear_tool_focus(deps)
        _vamp_set_focus(deps, None)
        _publish_focus(deps, "idle", None, None)
        return {
            "phase": "idle",
            "mint": None,
            "coin": None,
            "backlog_id": None,
            "round_id": None,
            "route": "stop",
            "last_action": "reject",
            "last_error": skip,
            **_RATING_RESET,
        }
    # a crashed pass may still have turns. keep them before we wipe the coin.
    _flush_transcript(deps, mint, "", "unfinished")
    # expand website redirects + gate, then linked x context, before first think
    if isinstance(coin, dict):
        coin = await _prepare_focus_website(deps, mint, coin)
        coin = await _prepare_focus_x(deps, mint, coin)
        coin = await _prepare_focus_socials(deps, mint, coin)
    deps.memory.begin_focus(mint)
    deps.session_calls = []
    deps.session_model = ""
    session_id = uuid.uuid4().hex
    search_started_at = time.time()
    deps.tools.set_focus("free", mint)
    _clear_tool_focus(deps)
    _vamp_set_focus(deps, mint)
    _publish_focus(deps, "searching", mint, coin if isinstance(coin, dict) else None)
    name = coin.get("name") or coin.get("symbol") or ""
    log.info("FOCUS %s %s", mint, name)
    _emit(
        deps,
        "focus",
        mint=mint,
        name=coin.get("name") or "",
        symbol=coin.get("symbol") or "",
        mcap_usd=(
            float(live_mcap)
            if isinstance(live_mcap, (int, float))
            else coin.get("market_cap_usd")
        ),
        fees_sol=coin.get("estimated_global_fees_sol"),
        fees_check_needed=bool(coin.get("fees_check_needed")),
        buy_sol=_required_sol(deps, {"coin": coin}, live_price),
    )
    return {
        "phase": "searching",
        "mint": mint,
        "coin": coin if isinstance(coin, dict) else {},
        "backlog_id": item.get("id"),
        "round_id": None,
        "last_error": None,
        "steps": 0,
        "last_peek_mcap": None,
        "last_peek_at": None,
        "last_peek_price_sol": None,
        "last_peek_sol_usd": None,
        "told_phase": None,
        "told_flat": None,
        "told_summary_empty": None,
        "chat_event_id": None,
        "route": "think",
        "session_id": session_id,
        "search_started_at": search_started_at,
        "last_model_at": None,
        "reject_kind": None,
        **_RATING_RESET,
    }


async def _think(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    deps = runtime.context
    mint = str(state.get("mint") or "")
    phase: Phase = state.get("phase") or "searching"  # type: ignore[assignment]
    mode = "locked" if phase == "locked" else "free"
    deps.tools.set_focus(mode, mint)
    # socket starts here, once the agent has the coin. not while it sat in the backlog.
    coin = state.get("coin") or {}
    await _arm_price_watch(deps, mint, coin if isinstance(coin, dict) else {})

    looks_done = int(state.get("steps") or 0)
    if phase != "locked" and _search_expired(state):
        return _queue_reject(
            deps,
            mint,
            looks_done,
            _SEARCH_TIMEOUT_REASON,
        )

    peek = await deps.tools.call("peek_price", mint=mint)
    window = deps.memory.prompt_window(mint)
    coin = state.get("coin") or {}
    mcap = None
    price_now = None
    sol_usd_now = None
    if isinstance(peek, dict) and peek.get("ok"):
        mcap = peek.get("fdv_usd")
        price_now = peek.get("price_sol")
        sol_usd_now = peek.get("sol_usd")
    now = time.time()
    since = since_last_peek(
        state.get("last_peek_mcap"),
        state.get("last_peek_at"),
        float(mcap) if isinstance(mcap, (int, float)) else 0.0,
        now,
    )
    peek_state: dict[str, Any] = {}
    if isinstance(mcap, (int, float)):
        peek_state = {"last_peek_mcap": float(mcap), "last_peek_at": now}
        if isinstance(price_now, (int, float)):
            peek_state["last_peek_price_sol"] = float(price_now)
        if isinstance(sol_usd_now, (int, float)):
            peek_state["last_peek_sol_usd"] = float(sol_usd_now)
    _emit(
        deps,
        "thinking",
        mint=mint,
        name=coin.get("name") or "",
        symbol=coin.get("symbol") or "",
        mcap_usd=mcap,
        since_last_pct=since.get("since_last_pct"),
        since_last_sec=since.get("since_last_sec"),
    )
    required = _required_sol(deps, state, price_now)
    settings = _settings(deps)
    # only while still searching. the buy size is no use to a bag we already hold.
    size_txt = None
    if phase != "locked":
        size_txt = size_line(
            live_ratio(price_now, coin), mcap, coin, settings, sol_usd_now
        )
    # opening = static coin field block (injected into system prompt). not a user card.
    opening = (getattr(window, "opening", None) or "").strip()
    onchain = ""
    if not opening:
        # safety net if focus skipped prepare (or website / x still unresolved)
        if isinstance(coin, dict):
            changed = False
            if str(coin.get("website") or "").strip() and not coin.get(
                "website_resolved"
            ):
                coin = await _prepare_focus_website(deps, mint, coin)
                changed = True
            if not coin.get("x_prepared"):
                coin = await _prepare_focus_x(deps, mint, coin)
                changed = True
            if not coin.get("social_prepared"):
                coin = await _prepare_focus_socials(deps, mint, coin)
                changed = True
            if changed:
                state = {**state, "coin": coin}
        is_otc = bool(isinstance(coin, dict) and coin.get("otc"))
        snapshot = await asyncio.to_thread(_coin_snapshot, mint, deps, is_otc)
        # buy_level is only for searching. holding card leaves it off.
        card_levels = None
        if phase != "locked":
            card_levels = levels_line(
                coin, settings, sol_usd_now, live_ratio(price_now, coin)
            )
        opening = render_coin_block(
            mint=mint,
            coin=coin if isinstance(coin, dict) else None,
            levels=card_levels,
            snapshot=snapshot,
        )
        if mint:
            deps.memory.set_opening(mint, opening)
        onchain = await asyncio.to_thread(_onchain_metrics, mint, True)
    allowed = _allowed_tools(deps, coin if isinstance(coin, dict) else None)
    card = opening
    if phase == "locked":
        card = card_without_buy_level(opening)
    full_prompt = prompt_for_phase(
        deps.prompt, phase, coin_block=card, allowed_tools=allowed
    )
    history: list[dict[str, str]] = []
    if mint:
        try:
            history = list(deps.memory.chat_turns(mint) or [])
        except Exception:  # noqa: BLE001
            history = []
    # every live think keeps the full searching or holding prompt and the card.
    # older chat turns can still be recapped. the system message stays full.
    messages, train_messages, seen, latest_look = _messages(
        full_prompt,
        state,
        peek,
        window,
        size_txt=size_txt,
        since=since,
        opening=card,
        onchain=onchain,
        memory=deps.memory,
        mint=mint,
        llm_mode=deps.llm_mode,
        full_prompt=full_prompt,
    )
    steps = int(state.get("steps") or 0) + 1
    # holding waits 15s. searching keeps the old gaps unless a bare wait sets 10s.
    deps.next_delay_sec = _HOLD_WAIT_SEC if phase == "locked" else None
    # vamp in the recent-events window → tighten reasoning in the grammar
    after_vamp = any(getattr(ev, "kind", "") == "vamp" for ev in (window.events or []))
    # vamp interrupt mid-prepare: clear and stop so the next tick rethinks
    if _abort_is(deps, "vamp"):
        log.info("VAMP interrupt %s — rethink with alert in events", mint)
        _clear_abort(deps)
        return _with_peek({"steps": steps, "route": "stop"}, peek_state)
    if _bag_flat(deps, phase, mint):
        log.info("FLAT %s — sold while preparing the think, writing thesis", mint)
        return {"route": "close"}
    if phase == "locked":
        last_at = state.get("last_model_at")
        gap = (now - float(last_at)) if isinstance(last_at, (int, float)) else None
        pct = since.get("since_last_pct") if isinstance(since, dict) else None
        first_holding = state.get("told_phase") != "locked"
        if not holding_should_call(
            first_holding=first_holding,
            last_error=state.get("last_error"),
            latest_look=latest_look,
            last_tool=last_tool_called(history),
            since_pct=float(pct) if isinstance(pct, (int, float)) else None,
            seconds_since_model=gap,
        ):
            log.info("HOLD QUIET %s — price inside 5%%, skipping the model", mint)
            # skipped look still becomes the previous look for the next check
            quiet = {
                "route": "stop",
                "last_action": "hold_quiet",
                "told_phase": "locked",
            }
            return _with_peek(quiet, peek_state)
    reply = ""
    # nothing rated yet this focus → both rating fields are required on this reply
    first_turn = state.get("rating") is None
    try:
        chat = _arm_chat(deps, state, mint, steps, phase)
        if hasattr(chat, "bind"):
            chat = chat.bind(
                format=decision_format(
                    phase,
                    after_vamp=after_vamp,
                    allowed_tools=allowed,
                    first_turn=first_turn,
                )
            )
        msg, aborted = await _call_model(chat, messages, deps.abort)
        seen["last_model_at"] = time.time()
        if aborted and _abort_is(deps, "vamp"):
            log.info("VAMP interrupt %s — rethink with alert in events", mint)
            _clear_abort(deps)
            return _with_peek({"steps": steps, "route": "stop"}, peek_state)
        if aborted or _bag_flat(deps, phase, mint):
            log.info("FLAT %s — sold during the think, writing thesis", mint)
            return {"route": "close"}
        reply = _message_text(msg)
        decision = decision_from_message(msg, required_sol=required)
        # tool on cooldown this think — refuse so the model picks another path
        if decision.tool and decision.tool not in allowed:
            raise DecisionInvalid(
                f"tool:{decision.tool} is on cooldown this think; "
                "pick another tool or decide"
            )
        if decision.tool == "website":
            # must name listed site(s) when several exist; cap 3; no inventing
            try:
                pick_website_targets(
                    coin if isinstance(coin, dict) else {},
                    decision.urls,
                )
            except ValueError as exc:
                raise DecisionInvalid(str(exc)) from exc
        if decision.tool == "ai":
            # question is checked in the schema. urls are optional but must be listed.
            try:
                pick_ai_urls(coin if isinstance(coin, dict) else {}, decision.urls)
            except ValueError as exc:
                raise DecisionInvalid(str(exc)) from exc
        require_post_vamp_reasoning(decision, after_vamp=after_vamp)
        require_first_rating(decision, first_turn=first_turn)
    except CloudUnavailable as exc:
        raw = exc_text(exc)
        _note_parse(chat, "call failed", raw)
        _save_think(deps, mint, messages, reply or None, error=raw)
        log.info("CLOUD UNAVAILABLE %s %s", mint, raw)
        if exc.exhausted or exc.fatal:
            deps.cloud_halt = True
        if phase == "locked":
            # bag stays open. tp/sl still runs. no reject, no thesis.
            failed = {"last_error": raw, "route": "stop", **seen}
            # failed think did not enter the chat. keep the old event cursor
            # so the next look still sees the tool result.
            failed["chat_event_id"] = state.get("chat_event_id")
            return _with_peek(failed, peek_state)
        return await _system_skip(
            deps,
            state,
            mint,
            "system reject: could not call the llm",
            steps=steps,
        )
    except (DecisionInvalid, Exception) as exc:  # noqa: BLE001
        raw = exc_text(exc)
        _note_parse(chat, "timed out" if _timed_out(exc) else "invalid", raw)
        _save_think(deps, mint, messages, reply or None, error=raw)
        # one timeout and we drop the coin. retrying just burns another 2 minutes.
        if phase != "locked" and _timed_out(exc):
            reason = "timed out before a decision"
            log.info("THINK TIMEOUT %s %s — rejecting", mint, raw)
            deps.memory.append_event(
                mint,
                "decision",
                {
                    "action": "reject",
                    "reasoning": reason,
                    "narrative": None,
                    "narrative_updated": False,
                },
            )
            _emit(deps, "error", mint=mint, error=reason)
            decision = ThinkDecision(
                action="reject", reasoning=reason, narrative=""
            )
            return _with_peek(
                {
                    "steps": steps,
                    "pending_decision": decision.model_dump(),
                    "last_error": reason,
                    "reject_kind": "timeout",
                    "route": "apply",
                    **seen,
                },
                peek_state,
            )
        # window ended while this failed think was in flight
        if phase != "locked" and _search_expired(state):
            return _with_peek(
                _queue_reject(
                    deps,
                    mint,
                    steps,
                    _SEARCH_TIMEOUT_REASON,
                ),
                peek_state,
            )
        # bad json — stay on the coin, do not trade
        _note_parse(chat, "coached", raw)
        note = coach_text(raw)
        log.info("THINK FAIL %s %s", mint, raw)
        deps.memory.append_event(mint, "error", {"error": note})
        _emit(deps, "error", mint=mint, error=note)
        # failed think still consumes the one-think suppress window
        deps.suppress_tool = None
        failed = {"steps": steps, "last_error": note, "route": "stop", **seen}
        failed["chat_event_id"] = state.get("chat_event_id")
        return _with_peek(failed, peek_state)

    tool_name = decision.tool
    action = decision.action
    # reject/sell + tool → ignore tool (no next think on this focus)
    if tool_name and action in _TERMINAL_ACTIONS:
        log.info("TOOL ignored on %s %s", action, mint)
        tool_name = None
        decision = decision.model_copy(update={"tool": None})

    # new rating (first reply, or a revision) goes into state with everything else
    seen = {**seen, **_rating_state(state, decision, steps, action, phase, tool_name)}

    # tool-only, or wait/hold + tool — fetch now; result on next think
    if tool_name and action in (None, "hold"):
        burn_look = action == "hold"
        _note_parse(chat, "accepted")
        _remember_call(deps, "think", steps, phase, train_messages, reply)
        return await _run_agent_tool(
            deps,
            state,
            mint,
            phase,
            window,
            messages,
            reply,
            decision,
            seen,
            peek_state,
            burn_look=burn_look,
            steps_if_burn=steps,
        )

    # action-only, or buy/revise + tool (tool runs in apply after the trade)
    _note_parse(chat, "accepted")
    _remember_call(deps, "think", steps, phase, train_messages, reply)
    _save_think(deps, mint, messages, reply)
    _remember_chat(deps, mint, messages, reply)
    prev = (window.summary or "").strip()
    narrative = decision.narrative.strip()
    narrative_updated = bool(narrative) and narrative != prev
    if narrative_updated:
        deps.memory.set_summary(mint, narrative)
    label = _label_action(action, phase)
    deps.memory.append_event(
        mint,
        "decision",
        {
            "action": label,
            "tool": tool_name,
            "reasoning": decision.reasoning,
            "narrative": narrative if narrative_updated else None,
            "narrative_updated": narrative_updated,
            "profit_pct": decision.profit_pct,
            "loss_pct": decision.loss_pct,
            "rating": decision.rating,
            "rating_reasoning": decision.rating_reasoning,
        },
    )
    log.info(
        "THINK %s phase=%s action=%s tool=%s rating=%s",
        mint,
        phase,
        label,
        tool_name or "-",
        decision.rating if decision.rating is not None else "-",
    )
    coin = state.get("coin") or {}
    shown_sol = decision.sol
    if action == "buy":
        sized = _required_sol(deps, state, price_now)
        if sized is not None:
            shown_sol = sized
    _emit(
        deps,
        "decision",
        mint=mint,
        name=coin.get("name") or "",
        symbol=coin.get("symbol") or "",
        action=label,
        tool=tool_name or "",
        narrative=narrative if narrative_updated else "",
        reasoning=decision.reasoning,
        sol=shown_sol,
        profit_pct=decision.profit_pct,
        loss_pct=decision.loss_pct,
        rating=decision.rating,
    )
    # bare wait/hold → 10s before next think
    if action == "hold" and not tool_name:
        deps.next_delay_sec = _HOLD_WAIT_SEC if phase == "locked" else _PURE_WAIT_SEC
    # this think did not run a tool → clear prior one-think suppress
    if not tool_name:
        deps.suppress_tool = None
    return _with_peek(
        {
            "steps": steps,
            "pending_decision": decision.model_dump(),
            "last_narrative": narrative if narrative_updated else prev,
            "last_error": None,
            "route": "apply",
            **seen,
        },
        peek_state,
    )


async def _apply(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    deps = runtime.context
    raw = state.get("pending_decision") or {}
    decision = ThinkDecision.model_validate(raw)
    phase = state.get("phase") or "searching"
    mint = str(state.get("mint") or "")
    if decision.action is None:
        err = "apply needs an action"
        log.info("SKIP %s %s", mint, err)
        return {"last_error": err, "last_action": None, "route": "stop"}
    allowed = _LOCKED_ACTIONS if phase == "locked" else _FREE_ACTIONS
    if decision.action not in allowed:
        err = f"{decision.action} not allowed while {phase}"
        log.info("SKIP %s %s", mint, err)
        return {"last_error": err, "last_action": decision.action, "route": "stop"}
    # reject/sell never keep a tool for a next think
    if decision.tool and decision.action in _TERMINAL_ACTIONS:
        decision = decision.model_copy(update={"tool": None})

    if (
        decision.action == "hold"
        and phase != "locked"
        and _search_expired(state)
    ):
        reason = _SEARCH_TIMEOUT_REASON
        log.info("SEARCH TIMEOUT %s — %s", mint, reason)
        state = {**state, "reject_kind": "search_timeout"}
        deps.memory.append_event(
            mint,
            "decision",
            {
                "action": "reject",
                "reasoning": reason,
                "narrative": None,
                "narrative_updated": False,
            },
        )
        decision = ThinkDecision(action="reject", reasoning=reason, narrative="")

    if decision.action == "hold":
        # hold can also move the levels, but only once there is a bag
        if phase == "locked" and (
            decision.profit_pct is not None or decision.loss_pct is not None
        ):
            result = await deps.tools.call(
                "set_tpsl", mint=mint, **_level_kwargs(decision)
            )
            if not result.get("ok"):
                return {
                    "last_error": result.get("error") or "tpsl failed",
                    "last_action": "hold",
                    "route": "stop",
                }
            deps.memory.append_event(
                mint,
                "levels",
                {
                    "via": "hold",
                    "profit_pct": decision.profit_pct,
                    "loss_pct": decision.loss_pct,
                },
            )
            log.info(
                "HOLD LEVELS %s tp=%s sl=%s",
                mint,
                decision.profit_pct,
                decision.loss_pct,
            )
        _emit(
            deps,
            "hold",
            mint=mint,
            phase=phase,
            narrative=decision.narrative,
            reasoning=decision.reasoning,
            profit_pct=decision.profit_pct,
            loss_pct=decision.loss_pct,
        )
        # kept focus after a vamp alert → vamp was not better
        if phase == "locked":
            _dismiss_seen_vamps(deps, mint)
        # bare hold pacing (wait/hold + tool already fetched in _think)
        if not decision.tool:
            deps.next_delay_sec = (
                _HOLD_WAIT_SEC if phase == "locked" else _PURE_WAIT_SEC
            )
        return {"last_action": "hold", "route": "stop"}

    if decision.action == "reject":
        rated = _last_rating(state)
        kind = str(state.get("reject_kind") or "agent")
        result = await deps.tools.call(
            "reject",
            mint=mint,
            reasoning=decision.reasoning,
            rating=rated[0],
            rating_reasoning=rated[1],
            reject_kind=kind,
            **_reject_fields(deps, state, mint, kind),
        )
        if not result.get("ok"):
            return {
                "last_error": result.get("error") or "reject failed",
                "route": "stop",
            }
        log.info("REJECT %s %s", mint, decision.reasoning)
        coin = state.get("coin") or {}
        _emit(
            deps,
            "reject",
            mint=mint,
            name=coin.get("name") or "",
            reasoning=decision.reasoning,
            narrative=decision.narrative,
        )
        # drop buffered vamps for this focus; close/release also clears
        _clear_vamp(deps)
        _clear_tool_focus(deps)
        # same close as a sell: thesis, then the next coin.
        return {"last_action": "reject", "reject_kind": kind, "route": "close"}

    if decision.action == "buy":
        fields = decision.buy_fields()
        # the peek at the start of the think can be a minute old. the fill
        # price is the live tick right now, and that is the one we gate on and size on.
        tick = await _live_tick(deps, mint)
        mcap = float(tick.fdv_usd) if tick is not None else None
        tick_price = float(tick.price_sol) if tick is not None else None
        coin_now = state.get("coin") if isinstance(state.get("coin"), dict) else {}
        sized = _required_sol(deps, state, tick_price)
        if sized is not None and sized > 0:
            fields["sol"] = sized
        low = buy_block(
            mcap,
            live_ratio(tick_price, coin_now),
            coin_now,
            _settings(deps),
            float(tick.sol_usd) if tick is not None else None,
        )
        if low:
            log.info("BUY BLOCKED %s %s", mint, low)
            deps.memory.append_event(mint, "error", {"error": low})
            coin = state.get("coin") or {}
            _emit(
                deps,
                "error",
                mint=mint,
                name=coin.get("name") or "",
                error=low,
            )
            return {"last_error": low, "last_action": "buy", "route": "stop"}
        result = await deps.tools.call("buy", mint=mint, tick=tick, **fields)
        if not result.get("ok"):
            return {
                "last_error": result.get("error") or "buy failed",
                "last_action": "buy",
                "route": "stop",
            }
        deps.tools.set_focus("locked", mint)
        rid = ((result.get("fill") or {}).get("position") or {}).get("round_id")
        if rid is not None:
            _stamp_buy(deps, state, int(rid))
        log.info(
            "BUY %s sol=%s tp=%s sl=%s",
            mint,
            fields["sol"],
            fields["profit_pct"],
            fields["loss_pct"],
        )
        coin = state.get("coin") or {}
        filled = (result.get("fill") or {}).get("fdv_usd")
        if isinstance(filled, (int, float)):
            mcap = float(filled)
        deps.memory.append_event(
            mint,
            "buy",
            {
                "sol": fields["sol"],
                "buy_mcap_usd": mcap,
                "impact_pct": _impact(result),
                "profit_pct": fields["profit_pct"],
                "loss_pct": fields["loss_pct"],
            },
        )
        _emit(
            deps,
            "buy",
            mint=mint,
            name=coin.get("name") or "",
            sol=fields["sol"],
            mcap_usd=mcap,
            profit_pct=fields["profit_pct"],
            loss_pct=fields["loss_pct"],
        )
        # searching hits land on the first locked think
        _flush_vamp_events(deps, mint)
        coin_now = state.get("coin") if isinstance(state.get("coin"), dict) else None
        _publish_focus(deps, "locked", mint, coin_now)
        # buy + tool → fetch now so the first locked think already has it
        if decision.tool:
            coin = await _fetch_tool_into_memory(
                deps,
                mint,
                decision.tool,
                decision.reasoning,
                coin if isinstance(coin, dict) else {},
                chosen_url=decision.urls,
                question=decision.question,
            )
        else:
            deps.suppress_tool = None
        return {
            "phase": "locked",
            "coin": coin if isinstance(coin, dict) else state.get("coin"),
            "last_action": "buy",
            "round_id": int(rid) if rid is not None else state.get("round_id"),
            "route": "stop",
        }

    if decision.action == "revise_tpsl":
        result = await deps.tools.call("set_tpsl", mint=mint, **_tpsl_kwargs(decision))
        if not result.get("ok"):
            return {
                "last_error": result.get("error") or "tpsl failed",
                "last_action": "revise_tpsl",
                "route": "stop",
            }
        deps.memory.append_event(
            mint,
            "levels",
            {
                "via": "revise_tpsl",
                "profit_pct": decision.profit_pct,
                "loss_pct": decision.loss_pct,
                "reasoning": decision.reasoning,
            },
        )
        log.info("TPSL %s %s", mint, decision.reasoning)
        _emit(
            deps,
            "revise_tpsl",
            mint=mint,
            narrative=decision.narrative,
            reasoning=decision.reasoning,
            profit_pct=decision.profit_pct,
            loss_pct=decision.loss_pct,
        )
        # kept focus after a vamp alert → vamp was not better
        _dismiss_seen_vamps(deps, mint)
        coin = state.get("coin") or {}
        if decision.tool:
            coin = await _fetch_tool_into_memory(
                deps,
                mint,
                decision.tool,
                decision.reasoning,
                coin if isinstance(coin, dict) else {},
                chosen_url=decision.urls,
                question=decision.question,
            )
        else:
            deps.suppress_tool = None
        return {
            "coin": coin if isinstance(coin, dict) else state.get("coin"),
            "last_action": "revise_tpsl",
            "route": "stop",
        }

    # sell
    result = await deps.tools.call("sell", mint=mint, **decision.sell_fields())
    if not result.get("ok"):
        return {
            "last_error": result.get("error") or "sell failed",
            "last_action": "sell",
            "route": "stop",
        }
    flat = (result.get("fill") or {}).get("position") is None
    log.info("SELL %s flat=%s", mint, flat)
    sold_mcap = (result.get("fill") or {}).get("fdv_usd")
    if not isinstance(sold_mcap, (int, float)):
        sold_mcap = state.get("last_peek_mcap")
    deps.memory.append_event(
        mint,
        "sell",
        {
            "flat": flat,
            "sell_mcap_usd": sold_mcap,
            "impact_pct": _impact(result),
            **decision.sell_fields(),
        },
    )
    fill = result.get("fill") or {}
    _emit(
        deps,
        "sell",
        mint=mint,
        flat=flat,
        narrative=decision.narrative,
        sol=fill.get("sol"),
        pnl_sol=fill.get("pnl_sol"),
        pnl_pct=fill.get("pnl_pct"),
    )
    if flat:
        return {"last_action": "sell", "route": "close"}
    return {"last_action": "sell", "route": "stop"}


async def _release(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    """left the coin without a closed trade (reject)."""
    deps = runtime.context
    mint = str(state.get("mint") or "")
    if mint:
        # keep the step log on the reject row, then drop the sliding copy
        await _stop_price_watch(deps, mint)
        coin = state.get("coin") or {}
        _flush_transcript(
            deps,
            mint,
            str(coin.get("symbol") or coin.get("name") or ""),
            "reject",
        )
        deps.memory.save_reject_log(mint)
        deps.memory.drop_focus(mint)
    _clear_abort(deps)
    _clear_vamp(deps)
    _clear_tool_focus(deps)
    _vamp_set_focus(deps, None)
    _publish_focus(deps, "idle", None, None)
    deps.tools.set_focus("free", None)
    return {
        "phase": "idle",
        "mint": None,
        "coin": None,
        "round_id": None,
        "backlog_id": None,
        "pending_decision": None,
        "last_peek_mcap": None,
        "last_peek_at": None,
        "told_phase": None,
        "told_flat": None,
        "told_summary_empty": None,
        "route": "stop",
        **_RATING_RESET,
    }


async def _close(state: LoopState, runtime: Runtime[LoopDeps]) -> LoopState:
    """full history → thesis → unlock. one model call."""
    deps = runtime.context
    mint = str(state.get("mint") or "")
    history = deps.memory.history_for_thesis(mint) if mint else []
    summary = deps.memory.prompt_window(mint).summary if mint else ""
    rid = state.get("round_id")
    rejected = state.get("last_action") in ("reject", "system_reject")
    # system skip, or the cloud died: do not ask the model for a thesis
    skip_thesis = state.get("last_action") == "system_reject" or deps.cloud_halt
    if rid is not None and not rejected:
        try:
            deps.memory.save_round_rating(
                int(rid), list(state.get("rating_history") or [])
            )
        except Exception as exc:  # noqa: BLE001
            log.info("RATING NOT STORED round=%s %s", rid, exc)
    facts = deps.memory.round_row(int(rid)) if rid is not None else None
    thesis = summary
    err = None
    prompt = (
        load_reject_thesis_prompt()
        if rejected
        else (deps.thesis_prompt or load_thesis_prompt())
    )
    thesis_messages = _thesis_messages(
        prompt, state, history, facts, narrative=summary
    )
    reply = ""
    try:
        if skip_thesis:
            thesis = ""
            log.info("THESIS SKIPPED %s — llm was not called", mint)
        else:
            chat = _arm_chat(
                deps,
                state,
                mint,
                int(state.get("steps") or 0) + 1,
                "close",
            )
            if hasattr(chat, "bind"):
                chat = chat.bind(format="json")
            msg = await chat.ainvoke(thesis_messages)
            reply = _message_text(msg)
            parsed = _parse_thesis(reply)
            thesis = parsed or summary
            _note_parse(chat, "accepted" if parsed else "invalid")
            if parsed:
                _remember_call(
                    deps,
                    "thesis",
                    int(state.get("steps") or 0) + 1,
                    "close",
                    thesis_messages,
                    reply,
                )
            if mint:
                deps.memory.add_turn(mint, render_thesis(thesis_messages, reply))
    except Exception as exc:  # noqa: BLE001
        err = exc_text(exc)
        log.info("THESIS FAIL %s %s", mint, err)
        thesis = summary or f"thesis failed: {err}"
        if mint:
            deps.memory.add_turn(
                mint, render_thesis(thesis_messages, reply or None, error=err)
            )

    saved_pnl = None
    saved_held = None
    if rejected and mint:
        try:
            deps.memory.save_reject_log(mint)
        except Exception as exc:  # noqa: BLE001
            log.info("REJECT LOG NOT STORED %s %s", mint, exc)
        if thesis.strip() and not skip_thesis:
            try:
                from archetype.agent.store import write_reject_thesis

                write_reject_thesis(deps.memory.ledger_path, mint, thesis)
            except Exception as exc:  # noqa: BLE001
                log.info("REJECT THESIS NOT STORED %s %s", mint, exc)
    elif rid is not None and mint:
        try:
            deps.memory.save_round_log(int(rid), mint)
        except Exception as exc:  # noqa: BLE001
            log.info("LOG NOT STORED %s %s", mint, exc)
    if rid is not None and thesis.strip():
        try:
            saved = deps.memory.write_thesis(int(rid), thesis)
            saved_pnl = saved.pnl_sol
            saved_held = saved.time_held_seconds
            log.info(
                "THESIS %s pnl=%s held=%ss | %s",
                mint,
                saved.pnl_sol,
                saved.time_held_seconds,
                thesis.replace("\n", " ")[:400],
            )
        except ValueError as exc:
            err = str(exc)
            log.info("THESIS NOT STORED %s %s", mint, exc)
    coin = state.get("coin") or {}
    thesis_emit: dict[str, Any] = {
        "mint": mint,
        "name": (facts or {}).get("name") or coin.get("name") or "",
        "thesis": thesis,
    }
    if not rejected:
        thesis_emit["pnl_sol"] = (
            saved_pnl if saved_pnl is not None else (facts or {}).get("pnl_sol")
        )
        thesis_emit["held_sec"] = (
            saved_held
            if saved_held is not None
            else (facts or {}).get("time_held_seconds")
        )
    _emit(deps, "thesis", **thesis_emit)
    if mint:
        if rid is not None and not rejected:
            _stamp_close(deps, state, int(rid), history)
        # focus socket goes first, then the watch takes its own subscriptions
        await _stop_price_watch(deps, mint)
        await _write_cloud_session(deps, state, mint, rejected, rid)
        coin_label = str(
            (facts or {}).get("symbol")
            or coin.get("symbol")
            or coin.get("name")
            or ""
        )
        _flush_transcript(
            deps, mint, coin_label, "reject" if rejected else "closed"
        )
        deps.memory.drop_focus(mint)
    _clear_abort(deps)
    # trade/focus over — clear the in-memory vamp backlog (not migration fifo)
    _clear_vamp(deps)
    _clear_tool_focus(deps)
    _vamp_set_focus(deps, None)
    _publish_focus(deps, "idle", None, None)
    deps.tools.set_focus("free", None)
    return {
        "phase": "idle",
        "mint": None,
        "coin": None,
        "round_id": None,
        "backlog_id": None,
        "pending_decision": None,
        "last_peek_mcap": None,
        "last_peek_at": None,
        "told_phase": None,
        "told_flat": None,
        "told_summary_empty": None,
        "last_action": "thesis",
        "last_error": err,
        "last_narrative": thesis,
        "steps": int(state.get("steps") or 0) + 1,
        "route": "stop",
        "session_id": None,
        "search_started_at": None,
        "reject_kind": None,
        **_RATING_RESET,
    }


def _is_open(deps: LoopDeps, mint: str) -> bool:
    if deps.position_open is not None:
        return bool(deps.position_open(mint))
    pos = get_position(deps.memory.ledger_path, mint)
    return pos is not None and pos.tokens > 0


def _level_kwargs(decision: ThinkDecision) -> dict[str, Any]:
    """percents a hold sent. only the ones that are actually set."""
    out: dict[str, Any] = {}
    if decision.profit_pct is not None:
        out["profit_pct"] = decision.profit_pct
    if decision.loss_pct is not None:
        out["loss_pct"] = decision.loss_pct
    return out


def _tpsl_kwargs(decision: ThinkDecision) -> dict[str, Any]:
    """map decision fields onto set_tpsl (clear flag, not a null percent)."""
    fields = decision.tpsl_fields()
    out: dict[str, Any] = {}
    if "profit_pct" in fields:
        if fields["profit_pct"] is None:
            out["clear_profit"] = True
        else:
            out["profit_pct"] = fields["profit_pct"]
    if "loss_pct" in fields:
        if fields["loss_pct"] is None:
            out["clear_loss"] = True
        else:
            out["loss_pct"] = fields["loss_pct"]
    return out


async def _fetch_tool_into_memory(
    deps: LoopDeps,
    mint: str,
    kind: str,
    reasoning: str,
    coin: dict[str, Any],
    *,
    prior_events: list[Any] | None = None,
    chosen_url: str | list[str] | None = None,
    question: str | None = None,
) -> dict[str, Any]:
    """
    http fetch for one research tool → focus memory + live feed.

    sets suppress_tool so the next think omits this tool from the catalogue.
    returns possibly updated coin dict (dex may merge links).
    chosen_url is for website / ai: one listed url or a short list (max 3).
    question is only for ai.
    """
    prior = list(prior_events or [])
    if not prior:
        try:
            prior = list(deps.memory.prompt_window(mint).events or [])
        except Exception:  # noqa: BLE001
            prior = []
    explain = kind in ("safety", "dex", "wallets", "metrics", "website") and not any(
        getattr(ev, "kind", "") == kind for ev in prior
    )
    # metrics explain notes only matter on the first metrics event; keep same
    # pattern as safety/dex/wallets for the first delivery
    if kind == "metrics":
        explain = not any(getattr(ev, "kind", "") == "metrics" for ev in prior)
    coin_out = dict(coin or {})
    if kind == "dex":
        before = dict(coin_out)
        read = await asyncio.to_thread(fetch_dex, mint)
        text = dex_text(read, explain)
        coin_out = merge_dex_links(coin_out, read)
        # dex may fill an empty website — resolve + gate, then patch opening
        if str(coin_out.get("website") or "").strip():
            try:
                coin_out = await asyncio.to_thread(prepare_coin_website, coin_out)
            except Exception:  # noqa: BLE001
                log.debug("dex website prepare failed", exc_info=True)
            _rewrite_opening_website(deps, mint, coin_out)
        # same trigger as website: only when this dex call added/changed an x url
        if x_urls_changed(before, coin_out):
            coin_out.pop("x_prepared", None)
            coin_out.pop("x_fingerprint", None)
            try:
                coin_out = await asyncio.to_thread(
                    prepare_coin_x,
                    coin_out,
                    ledger_path=getattr(deps.tools, "ledger_path", None),
                    timeout=20.0,
                )
            except Exception:  # noqa: BLE001
                log.debug("dex x prepare failed", exc_info=True)
                coin_out["x_prepared"] = True
            _rewrite_opening_x(deps, mint, coin_out)
        if social_urls_changed(before, coin_out):
            coin_out.pop("social_prepared", None)
            coin_out.pop("social_fingerprint", None)
            try:
                coin_out = await asyncio.to_thread(
                    prepare_coin_socials,
                    coin_out,
                    ledger_path=getattr(deps.tools, "ledger_path", None),
                    timeout=12.0,
                )
            except Exception:  # noqa: BLE001
                log.debug("dex social prepare failed", exc_info=True)
                coin_out["social_prepared"] = True
            _rewrite_opening_socials(deps, mint, coin_out)
        ledger = getattr(deps.tools, "ledger_path", None)
        if ledger is not None:
            update_latest_coin_info(ledger, mint, coin_out)
    elif kind == "wallets":
        text = await asyncio.to_thread(_wallets, mint, explain)
    elif kind == "safety":
        text = await asyncio.to_thread(_safety, mint, explain)
    elif kind == "website":
        text = await asyncio.to_thread(
            _website, coin_out, explain, chosen_url
        )
    elif kind == "ai":
        text = await asyncio.to_thread(_ai, coin_out, mint, question, chosen_url)
    else:
        text = await asyncio.to_thread(_onchain_metrics, mint, explain)
    payload: dict[str, Any] = {"text": text, "reasoning": reasoning}
    extra: dict[str, Any] = {}
    if kind == "ai":
        # keep what was asked next to the answer so the next think can read both
        payload["question"] = " ".join(str(question or "").split())
        extra["question"] = payload["question"]
    deps.memory.append_event(mint, kind, payload)
    log.info("%s %s", kind.upper(), mint)
    _emit(
        deps,
        kind,
        mint=mint,
        name=coin_out.get("name") or "",
        symbol=coin_out.get("symbol") or "",
        text=text,
        reasoning=reasoning,
        **extra,
    )
    deps.suppress_tool = kind
    # ai restarts its cooldown. any other tool counts one step toward ai coming back
    if kind == "ai":
        deps.ai_cooldown = AI_COOLDOWN_CALLS
    elif deps.ai_cooldown > 0:
        deps.ai_cooldown -= 1
    return coin_out


async def _run_agent_tool(
    deps: LoopDeps,
    state: LoopState,
    mint: str,
    phase: str,
    window: Any,
    messages: list[dict[str, str]],
    reply: str,
    decision: ThinkDecision,
    seen: dict[str, Any],
    peek_state: dict[str, Any],
    *,
    burn_look: bool,
    steps_if_burn: int,
) -> LoopState:
    """
    tool-only or wait/hold+tool.

    tool-only does not burn a search look. wait/hold+tool burns one look
    (the wait/hold), then fetches the tool.
    """
    kind = decision.tool or "metrics"
    _save_think(deps, mint, messages, reply)
    _remember_chat(deps, mint, messages, reply)
    prev = (getattr(window, "summary", None) or "").strip()
    narrative = decision.narrative.strip()
    narrative_updated = bool(narrative) and narrative != prev
    if narrative_updated:
        deps.memory.set_summary(mint, narrative)

    if burn_look and decision.action == "hold":
        label = _label_action("hold", phase)
        deps.memory.append_event(
            mint,
            "decision",
            {
                "action": label,
                "tool": kind,
                "reasoning": decision.reasoning,
                "narrative": narrative if narrative_updated else None,
                "narrative_updated": narrative_updated,
                "rating": decision.rating,
                "rating_reasoning": decision.rating_reasoning,
            },
        )
        _emit(
            deps,
            "hold",
            mint=mint,
            phase=phase,
            narrative=narrative if narrative_updated else "",
            reasoning=decision.reasoning,
            tool=kind,
        )
        if phase == "locked":
            _dismiss_seen_vamps(deps, mint)

    coin = dict(state.get("coin") or {})
    coin = await _fetch_tool_into_memory(
        deps,
        mint,
        kind,
        decision.reasoning,
        coin,
        prior_events=list(getattr(window, "events", None) or []),
        chosen_url=decision.urls,
        question=decision.question,
    )
    # holding tool looks still wait 15s. searching tool looks use the normal gap.
    deps.next_delay_sec = _HOLD_WAIT_SEC if phase == "locked" else None
    return _with_peek(
        {
            # tool-only keeps prior steps; wait/hold+tool counts as one look
            "steps": steps_if_burn if burn_look else int(state.get("steps") or 0),
            "coin": coin,
            "last_narrative": narrative if narrative_updated else prev,
            "last_error": None,
            "last_action": f"{_label_action(decision.action, phase)}+{kind}"
            if decision.action
            else kind,
            "route": "stop",
            **seen,
        },
        peek_state,
    )


def _event_line(ev: Any) -> str:
    """tool blocks print in full. everything else stays a short json blob."""
    kind = getattr(ev, "kind", "")
    payload = getattr(ev, "payload", None)
    if kind in ("safety", "dex", "wallets", "vamp", "website") and isinstance(
        payload, dict
    ):
        # the block already starts with safety: / dex: / wallets: / vamp: / website:.
        return str(payload.get("text") or "").strip() or f"{kind}:"
    if kind == "ai" and isinstance(payload, dict):
        asked = str(payload.get("question") or "").strip()
        text = str(payload.get("text") or "").strip() or "ai: unavailable"
        # show the question so the answer has context on the next think
        return (f"- ai asked: {asked[:200]}\n" if asked else "") + text
    if kind == "metrics" and isinstance(payload, dict):
        why = str(payload.get("reasoning") or "").strip()
        text = str(payload.get("text") or "").strip()
        head = "- metrics"
        if why:
            head += f" ({why})"
        if not text:
            return head
        return head + "\n" + text
    blob = _compact(payload) if isinstance(payload, dict) else payload
    return f"- {kind} {json.dumps(blob, default=str)[:300]}"


def _compact(payload: dict[str, Any]) -> dict[str, Any]:
    """drop nulls. a wait used to echo profit_pct: null back at the model."""
    return {key: val for key, val in payload.items() if val is not None and val != ""}


def _safety(mint: str, explain: bool = False) -> str:
    """rug score, locks, bundlers, fees. http only, called again every time."""
    if not mint:
        return "safety: unavailable"
    try:
        from archetype.config import get_settings

        key = get_settings().solana_tracker_api_key
        return fetch_safety(mint, key, explain=explain)
    except Exception as exc:  # noqa: BLE001
        log.warning("safety failed %s: %s", mint, exc)
        return "safety: unavailable"


def _wallets(mint: str, explain: bool = False) -> str:
    """tracked kol holders ∩ this mint. helius + local db."""
    if not mint:
        return "wallets: unavailable"
    try:
        from archetype.config import get_settings

        settings = get_settings()
        read = fetch_wallets(
            mint,
            api_key=settings.helius_api_key,
            db_path=settings.data_dir / "kol_wallets.db",
        )
        return wallets_text(read, explain=explain)
    except Exception as exc:  # noqa: BLE001
        log.warning("wallets failed %s: %s", mint, exc)
        return "wallets: unavailable"


def _website(
    coin: dict[str, Any],
    explain: bool = False,
    chosen_url: str | list[str] | None = None,
) -> str:
    """domain age + urlscans + firecrawl summary for listed website url(s)."""
    try:
        from archetype.config import get_settings

        settings = get_settings()
        return fetch_website(
            coin,
            url_scans_key=settings.url_scans_api_key,
            firecrawl_key=settings.firecrawl_api_key,
            ledger_path=settings.resolved_trading_ledger_db(),
            explain=explain,
            timeout=15.0,
            chosen_url=chosen_url,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("website tool failed: %s", exc)
        return "website: unavailable"


def _ai(
    coin: dict[str, Any],
    mint: str,
    question: str | None,
    chosen_url: str | list[str] | None = None,
) -> str:
    """one groq web lookup for the agent's question. logs everything it does."""
    try:
        from archetype.config import get_settings

        settings = get_settings()
        urls = pick_ai_urls(coin, chosen_url)
        return ask_ai(
            question,
            urls,
            api_key=settings.groq_api_key,
            model=settings.ai_model,
            fallback_model=settings.ai_model_fallback,
            log_path=settings.data_dir / "ai_tool_calls.jsonl",
            log_context={
                "mint": mint,
                "name": coin.get("name"),
                "symbol": coin.get("symbol"),
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("ai tool failed %s: %s", mint, exc)
        return "ai: unavailable"


def _onchain_metrics(mint: str, explain: bool = False) -> str:
    """live holder and trade counts. jupiter + tracker, called again every time."""
    if not mint:
        return "onchain: unavailable"
    try:
        from archetype.config import get_settings

        key = get_settings().solana_tracker_api_key
        return fetch_onchain_metrics(mint, key, explain=explain)
    except Exception as exc:  # noqa: BLE001
        log.warning("onchain metrics failed %s: %s", mint, exc)
        return "onchain: unavailable"


def _coin_snapshot(mint: str, deps: LoopDeps, otc: bool = False) -> str:
    """jupiter + tracker + donate.gg + helius fee modes. one shot, then replayed."""
    if not mint:
        return ""
    rpc = getattr(deps.tools, "rpc", None)
    try:
        from archetype.config import get_settings

        key = get_settings().solana_tracker_api_key
        return fetch_coin_snapshot(mint, rpc, tracker_api_key=key, otc=otc)
    except Exception as exc:  # noqa: BLE001
        log.warning("coin snapshot failed %s: %s", mint, exc)
        return "coin snapshot: unavailable"


def _narrative_visible(events: list[Any], summary: str) -> bool:
    """true when one of the replayed events already says this narrative."""
    for ev in events:
        payload = getattr(ev, "payload", None)
        if isinstance(payload, dict) and payload.get("narrative") == summary:
            return True
    return False


def _delta(
    state: LoopState,
    peek: Any,
    window: Any,
    since: dict[str, Any] | None,
    onchain: str = "",
    size_text: str | None = None,
    *,
    include_events: bool = True,
) -> tuple[str, dict[str, Any]]:
    """
    only what changed since the last think.

    static coin fields live in the system prompt. this user message is live state.
    phase, a flat bag, and an empty summary are said once, then skipped.
    include_events is for the old last-5 block. the chat path leaves that off
    and adds only events the chat has not seen.
    """
    lines: list[str] = []
    phase = state.get("phase")
    # phase stays internal. the prompt already says searching or holding.
    if state.get("rating") is not None:
        lines.append(f"rating: {state.get('rating'):.1f}")

    holding = False
    peek_ok = isinstance(peek, dict) and bool(peek.get("ok"))
    if peek_ok:
        live_mcap = peek.get("fdv_usd")
        if isinstance(live_mcap, (int, float)):
            lines.append(f"mcap_usd: {live_mcap:,.0f}")
            if size_text:
                lines.append(size_text)
            # searching only. holding looks do not repeat the live-mcap sentence.
            if phase != "locked":
                lines.append(LIVE_BUY_NOTE)
        holding = bool(peek.get("holding"))
        if holding:
            lines.append(f"pnl_pct: {peek.get('pnl_pct')}")
            move = peek.get("price_move_pct")
            if isinstance(move, (int, float)):
                lines.append(f"price_move_pct: {move:.2f}")
            held = peek.get("held_sec")
            if isinstance(held, (int, float)):
                lines.append(f"held_sec: {int(held)}")
    elif isinstance(peek, dict):
        lines.append(f"peek_error: {peek.get('error')}")

    lines.append(since_last_line(since))

    # first think only. later thinks get a fresh block when the agent asks.
    block = (onchain or "").strip()
    if block:
        lines.append(block)

    summary = (getattr(window, "summary", None) or "").strip()
    events = list(getattr(window, "events", None) or [])
    told_empty = bool(state.get("told_summary_empty"))
    if include_events:
        if summary:
            told_empty = False
            if not _narrative_visible(events, summary):
                lines.append(f"summary: {summary}")
        elif not told_empty:
            lines.append("summary: (none yet)")
            told_empty = True

        lines.append("recent events:")
        if not events:
            lines.append("- (none)")
        for ev in events:
            lines.append(_event_line(ev))
    seen = {
        "told_phase": phase,
        "told_flat": True if (peek_ok and not holding) or state.get("told_flat") else False,
        "told_summary_empty": told_empty,
    }
    if holding:
        seen["told_flat"] = False
    return "\n".join(lines), seen


def _messages(
    prompt: str,
    state: LoopState,
    peek: Any,
    window: Any,
    size_txt: str | None = None,
    since: dict[str, Any] | None = None,
    opening: str | None = None,
    onchain: str = "",
    memory: Any = None,
    mint: str = "",
    llm_mode: str = "local",
    full_prompt: str | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any], str]:
    """
    live messages for the model, plus the full copy kept for training.

    live calls keep the full prompt, recap older calls, and drop a vamp
    once it has been dealt with. training keeps the full prompt and every
    full turn.
    """
    del opening  # coin block is already baked into the full prompt
    from archetype.config import get_settings
    from archetype.llm.chat_history import fit_chat, new_event_lines, prompt_budget

    delta, seen = _delta(
        state, peek, window, since, onchain, size_txt, include_events=False
    )
    history: list[dict[str, str]] = []
    if memory is not None and mint:
        try:
            history = list(memory.chat_turns(mint) or [])
        except Exception:  # noqa: BLE001
            history = []
        # narrative lives in the earlier replies once the chat has started
        if not history:
            summary = (getattr(window, "summary", None) or "").strip()
            if summary:
                delta = delta + "\nsummary: " + summary
            elif not state.get("told_summary_empty"):
                delta = delta + "\nsummary: (none yet)"
                seen["told_summary_empty"] = True
        try:
            fresh = memory.events_since(mint, state.get("chat_event_id"))
        except Exception:  # noqa: BLE001
            fresh = []
        lines, high = new_event_lines(fresh, state.get("chat_event_id"))
        if lines:
            delta = delta + "\n" + "\n".join(lines)
        seen["chat_event_id"] = high
    settings = get_settings()
    budget = prompt_budget(
        llm_mode,
        int(getattr(settings, "chat_prompt_tokens_local", 3000) or 3000),
        int(getattr(settings, "chat_prompt_tokens_cloud", 16000) or 16000),
    )
    train_system = full_prompt or prompt
    # training stays complete. no recap and no compact note.
    training = assemble_messages(train_system, history, delta)
    live_turns = history if not history else live_history(history)
    live = fit_chat(prompt, live_turns, delta, budget)
    return live, training, seen, delta


def _thesis_messages(
    prompt: str,
    state: LoopState,
    history: list[Any],
    facts: dict[str, Any] | None,
    narrative: str = "",
) -> list[dict[str, str]]:
    """close prompt. thesis.md already says what to write, so this is just the facts."""
    coin = state.get("coin") or {}
    facts = facts or {}
    # thesis.md already told it to summarize. only the numbers that exist.
    fields = {
        "mint": state.get("mint"),
        "name": facts.get("name") or coin.get("name") or "",
        "symbol": facts.get("symbol") or coin.get("symbol") or "",
        "pnl_sol": facts.get("pnl_sol"),
        "pnl_pct": facts.get("pnl_pct"),
        "held_seconds": facts.get("time_held_seconds"),
        "bought_sol": facts.get("bought_sol"),
        "sold_sol": facts.get("sold_sol"),
        "buy_mcap_usd": _event_mcap(history, "buy", "buy_mcap_usd"),
        "sell_mcap_usd": _event_mcap(history, ("tpsl", "sell"), "sell_mcap_usd"),
        "narrative": (narrative or "").strip() or None,
        "close_reason": _close_reason(state),
        **_rating_facts(state, facts),
    }
    lines = [f"{key}: {val}" for key, val in fields.items() if val not in (None, "")]
    if not history:
        lines.append("- (no events)")
    for ev in history:
        payload = ev.payload if isinstance(ev.payload, dict) else {"value": ev.payload}
        lines.append(
            f"- {ev.kind} {json.dumps(_compact(payload), default=str)[:500]}"
        )
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _event_mcap(
    history: list[Any], kind: str | tuple[str, ...], key: str
) -> float | None:
    """last market cap stored on a buy or a sell event."""
    kinds = (kind,) if isinstance(kind, str) else kind
    found: float | None = None
    for ev in history:
        if getattr(ev, "kind", None) not in kinds:
            continue
        payload = getattr(ev, "payload", None)
        if not isinstance(payload, dict):
            continue
        val = payload.get(key)
        if isinstance(val, (int, float)):
            found = float(val)
    return found


def _rating_state(
    state: LoopState,
    decision: ThinkDecision,
    step: int,
    action: str | None,
    phase: str,
    tool: str | None,
) -> dict[str, Any]:
    """
    state update for a reply that carried a rating. empty when it did not.

    a rating_reasoning with no rating is dropped (it has nothing to explain).
    """
    if decision.rating is None:
        return {}
    history = list(state.get("rating_history") or [])
    history.append(
        {
            "step": step,
            "rating": decision.rating,
            "reasoning": decision.rating_reasoning,
            "action": _label_action(action, phase) if action else None,
            "tool": tool,
        }
    )
    return {"rating": decision.rating, "rating_history": history}


def _last_rating(state: LoopState) -> tuple[float | None, str | None]:
    """latest rating and its reasoning, or (None, None) if it never rated this coin."""
    history = list(state.get("rating_history") or [])
    if not history:
        return state.get("rating"), None
    last = history[-1]
    return last.get("rating"), last.get("reasoning")


def _rating_facts(state: LoopState, facts: dict[str, Any] | None) -> dict[str, Any]:
    """first / last rating and how far the price really went, for the thesis facts."""
    facts = facts or {}
    rated = [
        h for h in (state.get("rating_history") or []) if h.get("rating") is not None
    ]
    initial = rated[0]["rating"] if rated else facts.get("rating_initial")
    final = rated[-1]["rating"] if rated else facts.get("rating_final")
    out: dict[str, Any] = {"rating_initial": initial, "rating_final": final}
    for key in ("peak_gain_pct", "max_drawdown_pct"):
        val = facts.get(key)
        out[key] = round(float(val), 2) if isinstance(val, (int, float)) else None
    return out


def _impact(result: Any) -> float | None:
    """price impact of the fill in a buy/sell tool result, 2 decimals. None if it filled at spot."""
    fill = result.get("fill") if isinstance(result, dict) else None
    val = fill.get("impact_pct") if isinstance(fill, dict) else None
    return round(float(val), 2) if isinstance(val, (int, float)) else None


async def _live_tick(deps: LoopDeps, mint: str) -> Any:
    """latest vault tick. this is the price a buy fills at, not the old peek."""
    live = getattr(deps.tools, "live", None)
    if live is None or not mint:
        return None
    tick = live.latest(mint)
    if tick is not None:
        return tick
    return await live.wait_latest(mint, timeout=5)


def _parse_thesis(raw: str) -> str:
    try:
        data = json.loads(_json_blob(raw))
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    text = data.get("thesis") or data.get("narrative") or ""
    return str(text).strip()


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", msg)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        bits: list[str] = []
        for block in content:
            if isinstance(block, str):
                bits.append(block)
            elif isinstance(block, dict):
                bits.append(str(block.get("text") or ""))
        return "".join(bits)
    return str(content)


def _json_blob(text: str) -> str:
    """pull the json object out of fences or a short preamble."""
    raw = text.strip()
    if "```" in raw:
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("```")]
        raw = "\n".join(lines).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        return raw[start : end + 1]
    return raw
