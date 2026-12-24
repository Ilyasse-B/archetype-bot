"""
per-coin chat for the think loop.

the system prompt is rebuilt every call and stays first. earlier user
and assistant turns follow. a long hold gets compacted so the prompt
stays inside the token budget.
"""

from __future__ import annotations

from typing import Any

# rough token count. qwen counts more than this, so the estimate is a bit high on purpose.
_CHARS_PER_TOKEN = 3

LOCAL_PROMPT_TOKENS = 3000
CLOUD_PROMPT_TOKENS = 16000


def estimate_tokens(text: str) -> int:
    """cheap token guess. good enough to stay under the local window."""
    n = len(text or "")
    if n <= 0:
        return 0
    return max(1, (n + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)


def messages_tokens(messages: list[dict[str, str]]) -> int:
    """tokens for a whole message list, including a little role overhead."""
    total = 0
    for msg in messages:
        total += 4 + estimate_tokens(str(msg.get("content") or ""))
    return total


def prompt_budget(llm_mode: str, local_cap: int = LOCAL_PROMPT_TOKENS, cloud_cap: int = CLOUD_PROMPT_TOKENS) -> int:
    """local stays under the 4096 window. cloud can keep a longer chat."""
    if (llm_mode or "").strip().lower() == "cloud":
        return max(500, int(cloud_cap))
    return max(500, int(local_cap))


def compact_note(turns: list[dict[str, str]]) -> str:
    """
    one short note for turns that no longer fit.

    uses the stored replies, not a second model call.
    """
    bits: list[str] = []
    for turn in turns:
        role = str(turn.get("role") or "")
        text = " ".join(str(turn.get("content") or "").split())
        if not text:
            continue
        if role == "assistant":
            bits.append("reply: " + text[:180])
        elif role == "user":
            bits.append("look: " + text[:140])
    if not bits:
        return "earlier in this coin: (no earlier turns kept)"
    # keep the note short. the newest dropped turns matter more than the first peek.
    kept = bits[-8:]
    return "earlier in this coin:\n" + "\n".join(kept)


def fit_chat(
    system: str,
    history: list[dict[str, str]],
    latest_user: str,
    budget: int,
) -> list[dict[str, str]]:
    """
    system first, then history, then the latest look.

    if that is over budget, drop the oldest turns into one compact note
    and keep the newest turns in full.
    """
    history = [dict(turn) for turn in history if str(turn.get("content") or "").strip()]
    messages = _assemble(system, history, latest_user, note="")
    if messages_tokens(messages) <= budget:
        return messages

    kept = list(history)
    dropped: list[dict[str, str]] = []
    # drop oldest turns, two at a time when they are a look plus its reply
    while kept and messages_tokens(_assemble(system, kept, latest_user, compact_note(dropped))) > budget:
        dropped.append(kept.pop(0))
        if kept and dropped[-1].get("role") == "user" and kept[0].get("role") == "assistant":
            dropped.append(kept.pop(0))
    note = compact_note(dropped) if dropped else ""
    messages = _assemble(system, kept, latest_user, note)
    # still too big: latest look stays, history goes into the note
    if messages_tokens(messages) > budget and kept:
        dropped.extend(kept)
        kept = []
        note = compact_note(dropped)
        messages = _assemble(system, kept, latest_user, note)
    return messages


def _assemble(
    system: str,
    history: list[dict[str, str]],
    latest_user: str,
    note: str,
) -> list[dict[str, str]]:
    """system, optional compact note, kept turns, latest user look."""
    out = [{"role": "system", "content": system}]
    if note:
        out.append({"role": "user", "content": note})
    for turn in history:
        role = str(turn.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        out.append({"role": role, "content": str(turn.get("content") or "")})
    out.append({"role": "user", "content": latest_user})
    return out


def new_event_lines(events: list[Any], seen_id: int | None) -> tuple[list[str], int]:
    """
    events the chat has not seen yet.

    decision rows are skipped. the assistant reply already has that json.
    returns the lines and the highest event id in this batch.
    """
    from archetype.llm.graph import _event_line

    last = int(seen_id or 0)
    lines: list[str] = []
    high = last
    for ev in events:
        ev_id = int(getattr(ev, "id", 0) or 0)
        if ev_id <= last:
            continue
        high = max(high, ev_id)
        kind = str(getattr(ev, "kind", "") or "")
        if kind == "decision":
            continue
        line = _event_line(ev).strip()
        if line:
            lines.append(line)
    return lines, high
