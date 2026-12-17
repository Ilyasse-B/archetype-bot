"""
turn one model reply into a decision.

action = trade verbs only. tool = research fetch (optional, alone or with action).
"""

from __future__ import annotations

import json
from typing import Any

from archetype.llm.decision import DecisionInvalid, ThinkDecision, parse_decision
from archetype.llm.tools_catalog import CALLABLE_TOOLS, is_callable_tool, norm_tool_name


# 0.0, 0.1 ... 1.0 — the only ratings the grammar can sample
RATING_VALUES = [round(i / 10, 1) for i in range(11)]


def _rating_props() -> dict[str, Any]:
    """the two rating fields. always the last two in any shape."""
    return {
        "rating_reasoning": {"type": "string", "minLength": 1, "maxLength": 400},
        "rating": {"type": "number", "enum": RATING_VALUES},
    }


def decision_format(
    phase: str,
    *,
    after_vamp: bool = False,
    allowed_tools: list[str] | tuple[str, ...] | None = None,
    first_turn: bool = False,
) -> dict[str, Any]:
    """
    ollama grammar for one decision.

    every reply must carry an action or a tool (see _split_branches), so tool-only
    and action-only both work but a reply with neither can't be sampled. the
    ThinkDecision check after parse stays as a backstop.

    before a buy, the grammar still requires both percents so a 3b cannot
    omit them; wait/reject/tool-only get those numbers stripped afterwards.

    rating_reasoning + rating are the last two keys of every reply. the grammar
    writes required keys first, then optional ones, so to keep them last on the
    first reply for a coin (where they are required) every key is required there
    (see _first_turn_shapes). after that they are optional and land last anyway.
    """
    searching = phase != "locked"
    actions = (
        ["buy", "reject", "wait"]
        if searching
        else ["hold", "sell", "revise_tpsl"]
    )
    if allowed_tools is None:
        tools = list(CALLABLE_TOOLS)
    else:
        tools = [t for t in allowed_tools if t in CALLABLE_TOOLS]

    reasoning_schema: dict[str, Any] = {"type": "string"}
    if after_vamp:
        reasoning_schema["minLength"] = 1
    if first_turn:
        return _first_turn_shapes(searching, actions, tools, reasoning_schema)

    required = ["reasoning"]
    # a 3b skips optional keys. force the two levels while it can still buy.
    if searching:
        required.extend(["profit_pct", "loss_pct"])
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": actions},
            "tool": {"type": "string", "enum": tools},
            # singular or list — coerce merges url into urls (max 3 listed)
            "url": {"type": "string"},
            "urls": _urls_schema(),
            # only meaningful with tool:"ai". coerce drops it for other tools.
            "question": {"type": "string"},
            "narrative": {"type": "string"},
            "reasoning": reasoning_schema,
            "profit_pct": _PROFIT,
            "loss_pct": _LOSS,
            **_rating_props(),
        },
        "required": required,
    }
    return _split_branches(schema, tools)


_PROFIT: dict[str, Any] = {"type": "number", "exclusiveMinimum": 0}
_LOSS: dict[str, Any] = {
    "type": "number",
    "exclusiveMinimum": 0,
    "exclusiveMaximum": 100,
}


def _urls_schema() -> dict[str, Any]:
    """1-3 listed sites. keep max in sync with website.MAX_WEBSITE_PICKS."""
    return {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": 3,
    }


def _first_turn_shapes(
    searching: bool,
    actions: list[str],
    tools: list[str],
    reasoning_schema: dict[str, Any],
) -> dict[str, Any]:
    """
    first reply for a coin: rating_reasoning + rating are required.

    the grammar writes required keys first (in declared order), then optional
    ones. making the ratings required alone would put them ahead of the
    optional keys, so every key a shape uses is required and listed in the
    order we want it written, ratings last. one shape per way of replying:
      action only / action + plain tool / action + website / action + ai,
      and the three tool shapes again without an action.
    """
    plain = [t for t in tools if t not in ("website", "ai")]

    def shape(
        *,
        action: bool,
        tool_enum: list[str] | None = None,
        urls: bool = False,
        question: bool = False,
    ) -> dict[str, Any]:
        props: dict[str, Any] = {}
        if action:
            props["action"] = {"type": "string", "enum": actions}
        if tool_enum is not None:
            props["tool"] = {"type": "string", "enum": tool_enum}
        if urls:
            props["urls"] = _urls_schema()
        if question:
            props["question"] = {"type": "string", "minLength": 1}
        props["narrative"] = {"type": "string"}
        props["reasoning"] = reasoning_schema
        if searching:
            props["profit_pct"] = _PROFIT
            props["loss_pct"] = _LOSS
        props.update(_rating_props())
        return {"type": "object", "properties": props, "required": list(props)}

    shapes = [shape(action=True)]
    for with_action in (True, False):
        if plain:
            shapes.append(shape(action=with_action, tool_enum=plain))
        if "website" in tools:
            shapes.append(
                shape(action=with_action, tool_enum=["website"], urls=True)
            )
        if "ai" in tools:
            shapes.append(
                shape(action=with_action, tool_enum=["ai"], question=True)
            )
    if len(shapes) == 1:
        return shapes[0]
    return {"anyOf": shapes}


def _split_branches(schema: dict[str, Any], tools: list[str]) -> dict[str, Any]:
    """
    every reply has to carry an action or a tool, enforced by the grammar itself.

    a 3b skips optional keys and used to send only reasoning + narrative, which the
    parser then threw out. so the grammar is `anyOf` these shapes:
      a) action is required (a non-ai tool may ride along)
      b) a non-ai tool is required (action optional, so tool-only works)
      c) tool "ai" with a required question (action optional)
    the question is optional elsewhere, hence the separate ai shape.
    """
    others = [t for t in tools if t != "ai"]

    def branch(**changes: Any) -> dict[str, Any]:
        out = json.loads(json.dumps(schema))
        out["required"] = [*schema["required"], *changes.get("add_required", [])]
        if "tool_enum" in changes:
            out["properties"]["tool"]["enum"] = changes["tool_enum"]
        elif changes.get("drop_tool"):
            out["properties"].pop("tool")
        return out

    shapes = [
        branch(add_required=["action"], tool_enum=others)
        if others
        else branch(add_required=["action"], drop_tool=True)
    ]
    if others:
        shapes.append(branch(add_required=["tool"], tool_enum=others))
    if "ai" in tools:
        shapes.append(branch(add_required=["tool", "question"], tool_enum=["ai"]))
    if len(shapes) == 1:
        return shapes[0]
    return {"anyOf": shapes}


def decision_from_message(msg: Any, *, required_sol: float | None) -> ThinkDecision:
    """
    turn one model reply into a decision.

    native tool_calls: if the name is a research tool, map to `tool`;
    otherwise treat the name as `action`.
    """
    calls = list(getattr(msg, "tool_calls", None) or [])
    if calls:
        call = calls[0]
        if isinstance(call, dict):
            name = str(call.get("name") or "")
            args = call.get("args") or {}
        else:
            name = str(getattr(call, "name", "") or "")
            args = getattr(call, "args", None) or {}
        if not isinstance(args, dict):
            raise DecisionInvalid(f"tool {name} args were not an object")
        return _from_payload(name, dict(args), required_sol)

    text = _message_text(msg).strip()
    if not text:
        raise DecisionInvalid("reply with action and/or tool json")
    try:
        data = json.loads(_json_blob(text))
    except json.JSONDecodeError as exc:
        raise DecisionInvalid(f"not json: {exc}") from exc
    if not isinstance(data, dict):
        raise DecisionInvalid("reply with a json object")
    return _from_dict(data, required_sol)


def _from_payload(
    name: str, args: dict[str, Any], required_sol: float | None
) -> ThinkDecision:
    """langchain-style single tool call / action name."""
    payload = dict(args)
    key = (name or "").strip().lower().replace("-", "_").replace(" ", "_")
    tool = norm_tool_name(key)
    if is_callable_tool(tool):
        payload.setdefault("tool", tool)
    elif key:
        payload.setdefault("action", name)
    return _from_dict(payload, required_sol)


def _from_dict(data: dict[str, Any], required_sol: float | None) -> ThinkDecision:
    payload = dict(data)
    action = payload.get("action")
    if isinstance(action, str) and action.strip().lower() == "buy":
        if payload.get("sol") in (None, ""):
            if required_sol is None:
                raise DecisionInvalid("buy size is not configured")
            payload["sol"] = required_sol
    return parse_decision(payload)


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
    return str(content or "")


def _json_blob(text: str) -> str:
    raw = text.strip()
    if "```" in raw:
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("```")]
        raw = "\n".join(lines).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        return raw[start : end + 1]
    return raw
