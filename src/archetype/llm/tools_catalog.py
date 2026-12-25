"""
callable tool catalogue for the trader prompt + grammar.

vamp stays a fed alert — not in CALLABLE_TOOLS, and not in this catalogue.
the vamp guidance lives on the alert itself.
"""

from __future__ import annotations

from typing import Any

# research tools the model may call on the "tool" field
CALLABLE_TOOLS: tuple[str, ...] = (
    "metrics",
    "safety",
    "dex",
    "wallets",
    "website",
    "ai",
)

_TOOL_ALIASES = {
    "onchain": "metrics",
    "rugcheck": "safety",
    "dexscreener": "dex",
    "dex_paid": "dex",
    "tracked": "wallets",
    "tracked_wallets": "wallets",
    "site": "website",
    "web": "website",
    "ask": "ai",
    "ask_ai": "ai",
}

# one-line blurbs. no rank numbers — those made safety look like the first call.
_TOOL_LINES: dict[str, str] = {
    "metrics": "metrics - holders, top holders, and the last 5 minutes of trades.",
    "safety": (
        "safety - rug score, insider networks, locked supply, bundlers, and fees. "
        "Useful before a buy, or again after a long hold, when you want a risk read."
    ),
    "dex": (
        "dex - whether the coin paid for a dexscreener profile, and how many "
        "boosts are active. Useful when you want to see whether the people running "
        "it spent on visibility."
    ),
    "wallets": (
        "wallets - how many tracked wallets hold this coin, and their average rating. "
        "Useful when you want to see whether other well performing traders currently hold it."
    ),
    "website": (
        "website - domain age, a legitimacy scan, and a short page summary. "
        "Useful when there is little context on what the coin is about, or when a "
        'listed site needs an overview. If more than one website/site line is on the '
        'card, call with "urls" as 1-3 of those listed urls (or "url" for one).'
    ),
    "ai": (
        "ai - one short question about a specific thing in this coin's narrative: "
        "the meme, a person, an event, a term, or a missing piece of context. "
        "Useful when you want more information to build the narrative and your "
        "understanding of what the coin is. Not for trading advice or what to do "
        '(buy, sell, hold, levels). Put the question in "question". Optional "urls" '
        "(1-3 website/site lines from the card) lets it read those pages."
    ),
}


def norm_tool_name(value: Any) -> str | None:
    """normalize a tool field to a callable name, or None if empty."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        return None
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return None
    return _TOOL_ALIASES.get(key, key)


def is_callable_tool(name: str | None) -> bool:
    """true when name is a real agent-callable tool."""
    return bool(name) and name in CALLABLE_TOOLS


def build_tools_section(
    allowed_tools: list[str] | tuple[str, ...] | None = None,
    *,
    phase: str = "searching",
) -> str:
    """
    tools block for the system prompt.

    only lists tools in allowed_tools (suppress drops one). vamp is not listed here.
    """
    if allowed_tools is None:
        allowed = list(CALLABLE_TOOLS)
    else:
        allowed = [t for t in allowed_tools if t in CALLABLE_TOOLS]

    lines = [
        'Tools. Call "tool" with one of these names (not "action"). One tool at a '
        "time. A tool only fetches info — it does not buy, sell, wait, reject, hold, "
        'or change your levels by itself. You may call a "tool" alone, or together '
        "with an action. If you call both, we run the action and fetch the tool; the "
        "tool result appears on your next think.",
        "After you use a tool, it is omitted from this list for the next think.",
    ]
    for name in CALLABLE_TOOLS:
        if name not in allowed:
            continue
        blurb = _TOOL_LINES[name]
        if phase == "locked" and name == "safety":
            blurb = blurb.replace(
                "Useful before a buy, or again after a long hold, when you want a risk read.",
                "Useful after a long hold when you want a fresh risk read.",
            )
        lines.append(blurb)
    # examples — only for tools still allowed
    if "metrics" in allowed:
        lines.append(
            '{"tool":"metrics","reasoning":"why you want a fresh metrics read"}'
        )
    if "safety" in allowed:
        lines.append(
            '{"action":"wait","tool":"safety","reasoning":"why wait and why this tool",'
            '"narrative":"what the coin is about"}'
            if phase != "locked"
            else '{"action":"hold","tool":"safety","reasoning":"why this tool while holding"}'
        )
    if "wallets" in allowed and phase != "locked":
        lines.append(
            '{"action":"buy","tool":"wallets","reasoning":"why buy and why this tool",'
            '"narrative":"what the coin is about","profit_pct":X,"loss_pct":Y}'
        )
    elif "dex" in allowed and phase == "locked":
        lines.append(
            '{"action":"hold","tool":"dex","reasoning":"why check boosts while holding"}'
        )
    if "website" in allowed:
        lines.append(
            '{"tool":"website","urls":["https://example.com/a","https://example.com/b"],'
            '"reasoning":"why these listed pages matter"}'
        )
    if "ai" in allowed:
        lines.append(
            '{"tool":"ai","question":"your short question about the topic behind the coin",'
            '"reasoning":"why this question helps you understand the coin"}'
        )
    return "\n".join(lines)
