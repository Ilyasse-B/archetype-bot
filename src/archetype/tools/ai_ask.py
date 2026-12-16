"""
ai question tool — one short, web-backed answer for the agent's question.

the local agent sets "tool":"ai" with a question (and maybe 1-3 card urls).
we ask groq (openai/gpt-oss-20b + browser_search), fall back to 120b only if
20b hits a usage limit, clean the answer up, and hand a short `ai: ...` block
back for the next think. nothing here decides a trade.

groq's browser_search burns tokens fast (the page dumps count as prompt), so the
outbound prompt stays tiny and tells the model to keep its web use small.
every call is logged in full (daemon log + a jsonl file) so quota use can be tuned.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from archetype.tools.dex import _norm
from archetype.tools.website import _normalize_chosen_urls, eligible_website_targets

log = logging.getLogger("archetype.tools.ai_ask")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-oss-20b"
DEFAULT_FALLBACK_MODEL = "openai/gpt-oss-120b"

# agent may point the lookup at up to this many card-listed pages
MAX_AI_URLS = 3
# what we send / keep. the local model reads the answer, so it stays small.
QUESTION_CAP = 400
ANSWER_CAP = 600
# room for a little reasoning plus a ~500 char answer
_MAX_COMPLETION_TOKENS = 600
_TIMEOUT_SEC = 45.0
_RETRY_5XX_SEC = 2.0

# groq sits behind cloudflare. a bare python UA got a 403 (error 1010).
_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# this text is what keeps free-tier tokens alive. keep it short.
SYSTEM_PROMPT = (
    "You answer one research question for a tool. Use live web search for current facts.\n"
    "- Answer the question factually and briefly: under 500 characters, short bullets "
    "or 2-4 tight sentences, no preamble.\n"
    "- Web budget: use at most ONE search query (topn 3 or fewer) and open at most ONE "
    "page. Do not browse widely. Stop as soon as you can answer.\n"
    "- If URLs are listed, open one of them first and skip a separate search when "
    "that page is enough.\n"
    "- If something is unknown or unclear, say so. Do not invent."
)

# browser_search citation markers like 【0†L7-L10】
_CITATION = re.compile(r"【[^】]*】")

# groq answers come back with fancy unicode (narrow nbsp, non-breaking hyphens,
# curly quotes). those chew extra tokens in the 3b's tiny context, so flatten them.
_ASCII_FIX = str.maketrans(
    {
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
        "\u2007": " ",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def pick_ai_urls(coin: dict[str, Any] | None, chosen: Any) -> list[str]:
    """
    optional urls for the ai tool. every one must be a website/site line on the card.

    none chosen is fine (returns []). raises ValueError on an unlisted url or >3.
    """
    picks = _normalize_chosen_urls(chosen)
    if not picks:
        return []
    if len(picks) > MAX_AI_URLS:
        raise ValueError(f"ai urls cap is {MAX_AI_URLS} listed sites per call")
    by_norm = {
        _norm(row.get("url")): str(row.get("url"))
        for row in eligible_website_targets(coin)
        if _norm(row.get("url"))
    }
    out: list[str] = []
    for raw in picks:
        key = _norm(raw)
        url = by_norm.get(key) if key else None
        if url is None:
            raise ValueError("ai urls must be website/site lines from the coin card")
        if url not in out:
            out.append(url)
    return out


def clean_question(question: Any) -> str:
    """collapse whitespace and cap the question so the outbound prompt stays small."""
    text = " ".join(str(question or "").split())
    if len(text) > QUESTION_CAP:
        text = text[: QUESTION_CAP - 1].rstrip() + "…"
    return text


def build_messages(question: str, urls: list[str] | None = None) -> list[dict[str, str]]:
    """system rules + the question (+ urls) as groq chat messages."""
    user = f"Question: {question}"
    if urls:
        user += "\nURLs:\n" + "\n".join(f"- {u}" for u in urls)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def clean_answer(text: Any) -> str:
    """strip citation markers + blank-line noise, then hard-cap for the local model."""
    out = _CITATION.sub("", str(text or "")).translate(_ASCII_FIX)
    # markdown bold is just noise for the local model
    out = out.replace("**", "")
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{2,}", "\n", out).strip()
    if len(out) > ANSWER_CAP:
        cut = out[: ANSWER_CAP - 1]
        # prefer a word boundary if one is close
        space = cut.rfind(" ")
        if space > ANSWER_CAP - 80:
            cut = cut[:space]
        out = cut.rstrip() + "…"
    return out


def ask_ai(
    question: Any,
    urls: list[str] | None = None,
    *,
    api_key: str,
    model: str = DEFAULT_MODEL,
    fallback_model: str | None = DEFAULT_FALLBACK_MODEL,
    timeout: float = _TIMEOUT_SEC,
    log_path: Path | None = None,
    log_context: dict[str, Any] | None = None,
) -> str:
    """
    ask groq one question with browser_search. returns "ai: <answer>" or "ai: unavailable".

    tries `model` first. only a usage limit (429 etc) on it moves us to `fallback_model`
    for one more try. everything about the call is logged, never the api key.
    """
    q = clean_question(question)
    url_list = list(urls or [])[:MAX_AI_URLS]
    key = (api_key or "").strip()
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "question": q,
        "urls": url_list,
        "context": dict(log_context or {}),
        "attempts": [],
    }
    started = time.monotonic()
    answer_raw = ""
    outcome = "unavailable"

    if not q:
        outcome = "no_question"
    elif not key:
        outcome = "no_key"
        log.warning("AI ask skipped — ARCHETYPE_GROQ_API_KEY is not set")
    else:
        log.info("AI ask q=%r urls=%s model=%s", q, url_list, model)
        messages = build_messages(q, url_list)
        models = [model]
        if fallback_model and fallback_model != model:
            models.append(fallback_model)
        for idx, name in enumerate(models):
            attempt = _call_groq(name, messages, key, timeout)
            record["attempts"].append(attempt)
            if attempt["content"]:
                answer_raw = attempt["content"]
                outcome = "ok" if idx == 0 else "ok_fallback"
                break
            if attempt["status"] == 200:
                # got a reply but no text (usually the reasoning ate the token budget)
                outcome = "empty"
                break
            if attempt["usage_limited"] and idx + 1 < len(models):
                log.warning(
                    "AI %s hit a usage limit (%s) — trying %s",
                    name,
                    attempt["error_message"],
                    models[idx + 1],
                )
                continue
            break

    final = clean_answer(answer_raw)
    result = f"ai: {final}" if final else "ai: unavailable"
    if not final and outcome in ("ok", "ok_fallback"):
        # text was only citation markers
        outcome = "empty"
    record["outcome"] = outcome
    record["answer_raw"] = answer_raw[:2000]
    record["answer"] = result
    record["answer_chars"] = len(final)
    record["elapsed_sec"] = round(time.monotonic() - started, 2)
    _log_record(record, log_path)
    return result


def _call_groq(
    model: str, messages: list[dict[str, str]], api_key: str, timeout: float
) -> dict[str, Any]:
    """
    one chat completion with browser_search. returns a flat summary of the attempt.

    one short retry on a 5xx, one retry with tool_choice=auto if the model skips the
    web tool. never raises — failures come back in the summary.
    """
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_completion_tokens": _MAX_COMPLETION_TOKENS,
        "reasoning_effort": "low",
        "include_reasoning": False,
        "tools": [{"type": "browser_search"}],
        "tool_choice": "required",
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": _UA,
        "Accept": "application/json",
    }
    attempt: dict[str, Any] = {
        "model": model,
        "status": None,
        "content": "",
        "usage_limited": False,
        "error_code": None,
        "error_message": None,
        "finish_reason": None,
        "usage": {},
        "tool_steps": [],
        "ratelimit": {},
        "tool_choice_relaxed": False,
        "elapsed_sec": 0.0,
    }
    started = time.monotonic()
    resp: httpx.Response | None = None
    retried_5xx = False
    while True:
        try:
            resp = httpx.post(GROQ_URL, json=body, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            attempt["error_code"] = type(exc).__name__
            attempt["error_message"] = str(exc)[:200] or type(exc).__name__
            resp = None
            break
        if resp.status_code in (500, 502, 503, 504) and not retried_5xx:
            retried_5xx = True
            log.warning("AI %s got %s — one quick retry", model, resp.status_code)
            time.sleep(_RETRY_5XX_SEC)
            continue
        # 120b sometimes answers from memory and groq 400s because we said "required".
        # same model again, tool optional this time.
        if (
            resp.status_code == 400
            and body["tool_choice"] == "required"
            and "tool choice is required" in resp.text.lower()
        ):
            body["tool_choice"] = "auto"
            attempt["tool_choice_relaxed"] = True
            log.warning("AI %s skipped the web tool — retrying with tool_choice=auto", model)
            continue
        break
    attempt["elapsed_sec"] = round(time.monotonic() - started, 2)
    if resp is None:
        log.warning("AI %s request failed: %s", model, attempt["error_message"])
        return attempt

    attempt["status"] = resp.status_code
    attempt["ratelimit"] = {
        k: v
        for k, v in resp.headers.items()
        if k.lower().startswith("x-ratelimit") or k.lower() == "retry-after"
    }
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200:
        err = data.get("error") if isinstance(data, dict) else None
        err = err if isinstance(err, dict) else {}
        attempt["error_code"] = err.get("code")
        attempt["error_message"] = str(err.get("message") or resp.text)[:300]
        attempt["usage_limited"] = resp.status_code in (413, 429) or (
            attempt["error_code"] == "rate_limit_exceeded"
        )
        log.warning(
            "AI %s http %s code=%s msg=%s",
            model,
            resp.status_code,
            attempt["error_code"],
            attempt["error_message"],
        )
        return attempt

    choice = ((data.get("choices") or [{}])[0]) if isinstance(data, dict) else {}
    msg = choice.get("message") or {}
    attempt["content"] = str(msg.get("content") or "").strip()
    attempt["finish_reason"] = choice.get("finish_reason")
    attempt["usage"] = _usage_summary(data.get("usage") or {})
    attempt["tool_steps"] = _tool_steps(msg)
    log.info(
        "AI %s ok %.1fs finish=%s tokens=%s steps=%s",
        model,
        attempt["elapsed_sec"],
        attempt["finish_reason"],
        attempt["usage"],
        [(s["type"], s["args"]) for s in attempt["tool_steps"]],
    )
    return attempt


def _usage_summary(usage: dict[str, Any]) -> dict[str, Any]:
    """the token numbers worth keeping for quota tuning."""
    details = usage.get("completion_tokens_details") or {}
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens"),
        "total_time": usage.get("total_time"),
    }


def _tool_steps(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """which web steps groq ran (query / topn / page opens). outputs are just counted."""
    steps: list[dict[str, Any]] = []
    for item in msg.get("executed_tools") or []:
        if not isinstance(item, dict):
            continue
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args[:200]}
        steps.append(
            {
                "type": item.get("type") or item.get("name"),
                "args": args if isinstance(args, dict) else {},
                "output_chars": len(str(item.get("output") or "")),
            }
        )
    return steps


def _log_record(record: dict[str, Any], log_path: Path | None) -> None:
    """one summary line in the daemon log + the full record in the jsonl file."""
    log.info(
        "AI done outcome=%s elapsed=%ss chars=%s attempts=%s",
        record.get("outcome"),
        record.get("elapsed_sec"),
        record.get("answer_chars"),
        [(a["model"], a["status"]) for a in record["attempts"]],
    )
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("AI jsonl log failed: %s", exc)
