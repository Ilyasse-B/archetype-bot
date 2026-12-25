"""
shorter live thinks.

the first call of a coin keeps the full system prompt. later calls get a
short reminder. completed calls older than the last 3 become recaps.
vamp text drops out of live history after it has been dealt with.
training records still use the full prompt and the full turns.
"""

from __future__ import annotations

import json
import re
from typing import Any

# last 3 completed calls stay full. older ones become recaps.
KEEP_FULL_CALLS = 3

_VAMP_START = "Vamp alert"
_TOOL_MARKERS = (
    "safety:",
    "dex:",
    "wallets:",
    "website:",
    "onchain (live):",
    "ai asked:",
    "- metrics",
    "- ai asked",
)


def card_without_buy_level(coin_block: str) -> str:
    """holding card drops the buy floor / sol size line."""
    kept = [
        ln
        for ln in (coin_block or "").splitlines()
        if not ln.startswith("buy_level:") and not ln.startswith("buy_levels_usd:")
    ]
    return "\n".join(kept).strip()


def strip_vamp(text: str) -> str:
    """drop a vamp alert block from a look. other lines stay."""
    lines = (text or "").splitlines()
    out: list[str] = []
    skipping = False
    for ln in lines:
        if ln.startswith(_VAMP_START):
            skipping = True
            continue
        if skipping:
            # vamp block runs until a blank line or a new look field
            if not ln.strip():
                skipping = False
                continue
            if ln.startswith(
                (
                    "name:",
                    "matched:",
                    "pairing:",
                    "in your json reply",
                    "symbol:",
                )
            ):
                continue
            skipping = False
        out.append(ln)
    return "\n".join(out).strip()


def _pairs(history: list[dict[str, str]]) -> list[tuple[dict[str, str], dict[str, str] | None]]:
    """group chat turns into look + reply calls. a stray turn stays alone."""
    pairs: list[tuple[dict[str, str], dict[str, str] | None]] = []
    i = 0
    turns = [dict(t) for t in history if str(t.get("content") or "").strip()]
    while i < len(turns):
        role = str(turns[i].get("role") or "")
        if role == "user" and i + 1 < len(turns) and turns[i + 1].get("role") == "assistant":
            pairs.append((turns[i], turns[i + 1]))
            i += 2
            continue
        pairs.append((turns[i], None))
        i += 1
    return pairs


def live_history(history: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    live chat for a later think.

    vamp drops after the call that followed the alert. calls older than
    the last 3 become one recap block, oldest first.
    """
    pairs = _pairs(history)
    # vamp stays on the alert look and on the next completed call
    cleaned: list[tuple[dict[str, str], dict[str, str] | None]] = []
    for idx, (look, reply) in enumerate(pairs):
        later = len(pairs) - idx - 1
        text = str(look.get("content") or "")
        # after the next call has finished, later live history drops the vamp
        if later >= 1 and _VAMP_START in text:
            look = {**look, "content": strip_vamp(text)}
        cleaned.append((look, reply))

    if len(cleaned) <= KEEP_FULL_CALLS:
        out: list[dict[str, str]] = []
        for look, reply in cleaned:
            out.append(look)
            if reply is not None:
                out.append(reply)
        return out

    older = cleaned[:-KEEP_FULL_CALLS]
    recent = cleaned[-KEEP_FULL_CALLS:]
    recap_bits: list[str] = []
    prev_narrative = ""
    for look, reply in older:
        recap_bits.extend(recap_look(str(look.get("content") or "")))
        if reply is not None:
            line, prev_narrative = recap_reply(
                str(reply.get("content") or ""), prev_narrative
            )
            if line:
                recap_bits.append(line)
    out = []
    if recap_bits:
        out.append({"role": "user", "content": "earlier:\n" + "\n".join(recap_bits)})
    for look, reply in recent:
        out.append(look)
        if reply is not None:
            out.append(reply)
    return out


def recap_look(text: str) -> list[str]:
    """short facts from one stored look. surrounding notes are dropped."""
    lines = (text or "").splitlines()
    bits: list[str] = []
    buy = _buy_recap(text)
    if buy:
        bits.append(buy)
    look = _look_recap(lines, text)
    if look:
        bits.append(look)
    onchain = _onchain_recap(lines)
    if onchain:
        bits.append(onchain)
    for tool in ("safety", "dex", "wallets", "website"):
        block = _tool_recap(lines, tool)
        if block:
            bits.append(block)
    ai = _ai_recap(lines)
    if ai:
        bits.extend(ai)
    vamp = _vamp_recap(lines)
    if vamp:
        bits.append(vamp)
    levels = _levels_recap(text)
    if levels:
        bits.append(levels)
    err = _error_recap(text)
    if err:
        bits.append(err)
    blocked = _buy_blocked_recap(text)
    if blocked:
        bits.append(blocked)
    peek = _field(lines, "peek_error")
    if peek:
        bits.append(f"peek failed: {peek}")
    if not bits:
        short = " ".join((text or "").split())
        bits.append("look: " + short[:140])
    return bits


def recap_reply(text: str, prev_narrative: str = "") -> tuple[str, str]:
    """one 'you:' line for an old reply. narrative only if it changed."""
    data = _json_obj(text)
    narrative = prev_narrative
    if not data:
        short = " ".join((text or "").split())
        return ("you: " + short[:180], narrative)
    parts: list[str] = []
    action = str(data.get("action") or "").strip()
    tool = str(data.get("tool") or "").strip()
    if action:
        parts.append(action)
    if tool:
        parts.append(f"tool {tool}")
    if data.get("profit_pct") is not None:
        parts.append(f"profit_pct {_plain(data.get('profit_pct'))}")
    if data.get("loss_pct") is not None:
        parts.append(f"loss_pct {_plain(data.get('loss_pct'))}")
    if data.get("rating") is not None:
        parts.append(f"rating {_plain(data.get('rating'))}")
    head = ", ".join(parts) if parts else "reply"
    reason = str(data.get("reasoning") or "").strip()
    line = f"you: {head}."
    if reason:
        line = f"you: {head}. {reason}"
    new_narr = str(data.get("narrative") or "").strip()
    if new_narr and new_narr != prev_narrative:
        line += f" narrative: {new_narr}"
        narrative = new_narr
    return line, narrative


def reminder_prompt(
    *,
    phase: str,
    name: str,
    symbol: str,
    rating: float | None,
    allowed_tools: list[str] | tuple[str, ...] | None,
    latest_look: str,
    last_tool: str | None = None,
) -> str:
    """short system prompt for every call after the first one on this coin."""
    coin = (name or "").strip() or "this coin"
    ticker = (symbol or "").strip()
    label = f"{coin} ({ticker})" if ticker else coin
    tools = [t for t in (allowed_tools or []) if t]
    tool_line = ", ".join(tools) if tools else "none"
    look = latest_look or ""
    lines: list[str] = []
    if phase == "locked":
        lines.append(f"You already bought {label} coin and are currently holding it.")
        lines.append(
            "The actions you can take are hold, revise_tpsl, or sell, and you can call a tool to gather more information."
        )
    else:
        lines.append(f"You are still looking at {label}.")
        lines.append(
            "You have not bought yet, the actions you can take are: buy, reject, or wait. You can also call a tool for more information."
        )
        lines.append("A buy needs profit_pct and loss_pct.")
    if rating is not None:
        lines.append(f"Your current rating is {rating:.1f}.")
    if last_tool and _look_has_tool(look, last_tool):
        lines.append(f"The latest look includes the {last_tool} result you asked for.")
    if "- error" in look or look.strip().startswith("error"):
        lines.append(
            "The latest look includes an error from your last reply. Read that error and reply again."
        )
    if _VAMP_START in look:
        lines.append(
            "The latest look includes a vamp alert. Read that alert and say in reasoning why you keep this coin or leave it."
        )
    lines.append(f"Tools you can still call: {tool_line}.")
    lines.append("Reply with one JSON object. Include reasoning.")
    return "\n".join(lines)


def last_tool_called(history: list[dict[str, str]]) -> str | None:
    """tool name from the most recent assistant reply, if that reply called one."""
    for turn in reversed(history or []):
        if turn.get("role") != "assistant":
            continue
        data = _json_obj(str(turn.get("content") or ""))
        tool = str((data or {}).get("tool") or "").strip()
        return tool or None
    return None


def assemble_messages(
    system: str,
    history: list[dict[str, str]],
    latest_user: str,
) -> list[dict[str, str]]:
    """system, earlier turns, latest look. no compacting."""
    out = [{"role": "system", "content": system}]
    for turn in history:
        role = str(turn.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        out.append({"role": role, "content": str(turn.get("content") or "")})
    out.append({"role": "user", "content": latest_user})
    return out


def holding_should_call(
    *,
    first_holding: bool,
    last_error: str | None,
    latest_look: str,
    last_tool: str | None,
    since_pct: float | None,
    seconds_since_model: float | None,
) -> bool:
    """
    holding looks that still need the model.

    quiet price checks inside 5% and under 45s since the last model call skip.
    """
    if first_holding:
        return True
    if (last_error or "").strip():
        return True
    look = latest_look or ""
    if _VAMP_START in look:
        return True
    if "- error" in look:
        return True
    if last_tool and _look_has_tool(look, last_tool):
        return True
    if since_pct is None or abs(float(since_pct)) > 5.0:
        return True
    if seconds_since_model is None or seconds_since_model >= 45.0:
        return True
    return False


def _look_has_tool(look: str, tool: str) -> bool:
    """true when this look carries that tool's result."""
    text = look or ""
    if tool == "metrics":
        return "onchain (live):" in text or "- metrics" in text
    if tool == "ai":
        return "ai asked:" in text or text.strip().startswith("ai:")
    return f"{tool}:" in text or f"- {tool}" in text


def _look_recap(lines: list[str], text: str) -> str | None:
    """mcap, move, buy size or refusal, pnl, hold time."""
    mcap = _field(lines, "mcap_usd")
    if not mcap and "mcap_usd:" not in text:
        # still recap a holding look that lost the mcap line? skip
        if not any(ln.startswith("since last peek:") for ln in lines):
            return None
    bits: list[str] = []
    if mcap:
        bits.append(f"mcap {mcap}")
    move = _since_pct(lines)
    if move:
        bits.append(f"{move} since last look")
    if "a buy will be refused on this look" in text or "required_buy_sol: none" in text:
        bits.append("buy refused")
        if "under the buy floor" in text:
            bits.append("under the buy floor")
    else:
        sol = _buy_size(text)
        if sol:
            bits.append(f"buy size {sol} SOL")
            if "above the buy floor" in text:
                bits.append("above the buy floor")
    pnl = _field(lines, "pnl_pct")
    if pnl:
        bits.append(f"pnl {_round_pct(pnl)}%")
    held = _field(lines, "held_sec")
    if held:
        bits.append(f"held {held}s")
    if not bits:
        return None
    return "look: " + ", ".join(bits)


def _onchain_recap(lines: list[str]) -> str | None:
    """holders and flow numbers, notes stripped."""
    start = None
    for i, ln in enumerate(lines):
        if ln.startswith("onchain (live):") or ln.startswith("metrics:"):
            start = i + 1
            break
    if start is None:
        return None
    fields = {}
    for ln in lines[start:]:
        if not ln.strip() or ln.startswith("a gauge of the coin"):
            break
        if ":" not in ln:
            continue
        key, _, val = ln.partition(":")
        fields[key.strip()] = _bare(val)
    if not fields:
        return None
    order = (
        "holders",
        "top10_pct",
        "dev_pct",
        "snipers",
        "bundlers",
        "trades_5m",
        "deployer",
    )
    bits = []
    for key in order:
        if key not in fields:
            continue
        val = fields[key]
        if key in ("top10_pct", "dev_pct") and not str(val).endswith("%"):
            val = f"{val}%"
        # recap labels match the planned short names
        if key == "top10_pct":
            key = "top10"
        elif key == "dev_pct":
            key = "dev"
        if key == "trades_5m":
            val = _trades_slash(val)
        if key == "deployer":
            val = val.replace(", ", " / ").replace(" launched", " launched").replace(
                " graduated", " graduated"
            )
            val = val.replace(" launched / ", " launched / ")
        bits.append(f"{key} {val}")
    if not bits:
        return None
    # metrics tool reads use the metrics label. the first look uses onchain.
    label = "metrics" if any(ln.startswith("- metrics") for ln in lines) else "onchain"
    return f"{label}: " + ", ".join(bits)


def _tool_recap(lines: list[str], name: str) -> str | None:
    """one line of tool numbers. failed reads stay as unavailable."""
    joined = "\n".join(lines)
    if f"{name}: unavailable" in joined:
        return f"{name}: unavailable"
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == f"{name}:" or ln.startswith(f"{name}:"):
            start = i
            break
    if start is None:
        return None
    if lines[start].strip() != f"{name}:":
        # single line like "dex: unavailable" already handled
        rest = lines[start].split(":", 1)[1].strip()
        if rest:
            return f"{name}: {_bare(rest)}"
    fields: list[str] = []
    for ln in lines[start + 1 :]:
        if not ln.strip():
            break
        if ln.startswith("weigh this"):
            break
        if ":" not in ln:
            continue
        key, _, val = ln.partition(":")
        key = key.strip()
        val = _bare(val)
        if name == "safety" and key == "score":
            val = val.split(",")[0].strip()
        if name == "dex" and key == "dex paid":
            fields.append(f"paid {val}")
            continue
        if name == "dex" and key == "active boosts":
            fields.append(f"active boosts {val}")
            continue
        if name == "wallets" and key == "avg_rating":
            val = val.split(",")[0].strip()
        if name == "website" and key in ("scan_confidence", "scan_reasons", "source"):
            continue
        if name == "website" and key == "final_url":
            fields.append(val.split(" (redirected")[0].strip())
            continue
        if name == "website" and key == "scan_score":
            val = val.split(",")[0].strip()
        fields.append(f"{key} {val}" if name != "website" else (val if key == "summary" and False else f"{key} {val}"))
    if name == "website":
        # keep the planned website recap shape
        return _website_recap(lines[start + 1 :])
    if not fields:
        return None
    return f"{name}: " + ", ".join(fields)


def _website_recap(lines: list[str]) -> str | None:
    """url, age, verdict, score, summary."""
    got: dict[str, str] = {}
    for ln in lines:
        if not ln.strip() or ":" not in ln:
            if got:
                break
            continue
        key, _, val = ln.partition(":")
        got[key.strip()] = _bare(val)
    if not got:
        return None
    bits: list[str] = []
    url = got.get("final_url") or got.get("url")
    if url:
        bits.append(url.split(" (redirected")[0].strip())
    if got.get("domain_age_days"):
        bits.append(f"domain_age_days {got['domain_age_days']}")
    if got.get("scan_verdict"):
        bits.append(f"scan_verdict {got['scan_verdict']}")
    if got.get("scan_score"):
        bits.append(f"scan_score {got['scan_score'].split(',')[0].strip()}")
    if got.get("summary"):
        bits.append(f"summary: {got['summary']}")
    if not bits:
        return None
    return "website: " + ", ".join(bits)


def _ai_recap(lines: list[str]) -> list[str]:
    """question and answer, or unavailable."""
    out: list[str] = []
    for ln in lines:
        if ln.startswith("- ai asked:") or ln.startswith("ai asked:"):
            q = ln.split(":", 1)[1].strip()
            out.append(f"ai asked: {q}")
        elif ln.startswith("ai:"):
            out.append(ln.strip())
    return out


def _vamp_recap(lines: list[str]) -> str | None:
    """name, matched fields, pairing."""
    if not any(ln.startswith(_VAMP_START) for ln in lines):
        return None
    name = ""
    symbol = ""
    matched = ""
    pairing = ""
    for ln in lines:
        if ln.startswith("name:"):
            body = ln.split(":", 1)[1]
            body = body.split("(")[0].strip()
            if "symbol:" in body:
                name, _, symbol = body.partition("symbol:")
                name = name.strip()
                symbol = symbol.strip()
            else:
                name = body
        elif ln.startswith("matched:"):
            matched = ln.split(":", 1)[1].split("(")[0].strip()
        elif ln.startswith("pairing:"):
            pairing = ln.split(":", 1)[1].split("(")[0].strip()
    label = name or "?"
    if symbol:
        label = f"{name} ({symbol})"
    bits = [f"vamp: {label}"]
    if matched:
        bits.append(f"matched {matched}")
    if pairing:
        bits.append(f"pairing {pairing}")
    return ", ".join(bits)


def _buy_recap(text: str) -> str | None:
    """buy fill: sol, mcap, levels."""
    m = re.search(r"- buy (\{.*\})", text or "")
    if not m:
        return None
    data = _json_obj(m.group(1))
    if not data:
        return None
    bits = []
    if data.get("sol") is not None:
        bits.append(f"bought {_plain(data.get('sol'))} SOL")
    if data.get("buy_mcap_usd") is not None:
        try:
            bits.append(f"at mcap {float(data['buy_mcap_usd']):,.0f}")
        except (TypeError, ValueError):
            bits.append(f"at mcap {data.get('buy_mcap_usd')}")
    if data.get("profit_pct") is not None:
        bits.append(f"profit_pct {_plain(data.get('profit_pct'))}")
    if data.get("loss_pct") is not None:
        bits.append(f"loss_pct {_plain(data.get('loss_pct'))}")
    if not bits:
        return None
    # "bought 3 SOL at mcap 24,247, profit_pct 50, loss_pct 15"
    if len(bits) >= 2 and bits[1].startswith("at mcap"):
        head = f"{bits[0]} {bits[1]}"
        rest = bits[2:]
        return head + (", " + ", ".join(rest) if rest else "")
    return ", ".join(bits)


def _levels_recap(text: str) -> str | None:
    """revised take-profit and stop-loss."""
    m = re.search(r"- levels (\{.*\})", text or "")
    if not m:
        return None
    data = _json_obj(m.group(1))
    if not data:
        return None
    bits = []
    if data.get("profit_pct") is not None:
        bits.append(f"profit_pct {_plain(data.get('profit_pct'))}")
    if data.get("loss_pct") is not None:
        bits.append(f"loss_pct {_plain(data.get('loss_pct'))}")
    if not bits:
        return "levels changed"
    return "levels changed: " + ", ".join(bits)


def _error_recap(text: str) -> str | None:
    """coach sentence, without the json wrapper."""
    m = re.search(r'- error (\{.*\})', text or "")
    if not m:
        return None
    data = _json_obj(m.group(1))
    err = str((data or {}).get("error") or "").strip()
    if not err:
        return None
    return f"error: {err}"


def _buy_blocked_recap(text: str) -> str | None:
    """buy refused because market cap was under the floor, or unknown."""
    if "too low to buy" in (text or ""):
        m = re.search(
            r"market cap is \$([0-9,]+), under the buy floor of \$([0-9,]+)",
            text,
        )
        if m:
            return f"buy blocked: market cap ${m.group(1)}, under the buy floor of ${m.group(2)}"
        return "buy blocked: market cap under the buy floor"
    if "market cap is unknown, so the buy could not be checked" in (text or ""):
        return "buy blocked: market cap unknown"
    return None


def _field(lines: list[str], key: str) -> str | None:
    """value of a `key: value` look line."""
    prefix = f"{key}:"
    for ln in lines:
        if ln.startswith(prefix):
            return ln.split(":", 1)[1].strip()
    return None


def _since_pct(lines: list[str]) -> str | None:
    """percent from the since-last-peek line."""
    for ln in lines:
        if ln.startswith("since last peek:"):
            m = re.search(r"([+-]?\d+(?:\.\d+)?)%", ln)
            if m:
                return m.group(1) + "%"
    return None


def _buy_size(text: str) -> str | None:
    """sol size from required_buy_sol, if a buy can go through."""
    m = re.search(r"required_buy_sol:\s*([0-9.]+)", text or "")
    if m:
        return m.group(1)
    return None


def _bare(val: str) -> str:
    """drop the bracket note on a tool field."""
    text = (val or "").strip()
    if " (" in text:
        text = text.split(" (", 1)[0].strip()
    return text


def _trades_slash(val: str) -> str:
    """396 buys, 260 sells, ... -> 396 buys / 260 sells / ..."""
    return " / ".join(part.strip() for part in val.split(",") if part.strip())


def _round_pct(val: str) -> str:
    """pnl to 2 decimals when it is a number."""
    try:
        return f"{float(val):.2f}"
    except (TypeError, ValueError):
        return val


def _plain(val: Any) -> str:
    """3.0 -> 3, 0.7 stays 0.7."""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if num.is_integer():
        return str(int(num))
    return str(num)


def _json_obj(text: str) -> dict[str, Any] | None:
    """first json object in the text, or None."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
