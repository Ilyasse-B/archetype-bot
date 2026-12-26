"""
fed x coin-card context from fxtwitter.

focus path: collect linked x urls, fetch post/chain/profile, extract
gated sites from post bodies, bake agent-facing lines onto the coin.
not a callable tool — website tool still does the page scan.
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from archetype.tools.dex import _norm
from archetype.tools.website import (
    resolve_website_url,
    showable_website,
    url_gates_pass,
)
from archetype.tools.x_cache import x_cache_get, x_cache_put

log = logging.getLogger("archetype.tools.x_context")

_UA = "Mozilla/5.0 (compatible; ArchetypeBot/0.1; +https://localhost)"
_FX = "https://api.fxtwitter.com"
_FOCUS_TIMEOUT = 20.0
_ONE_GET_TIMEOUT = 4.0
_PROFILE_TIMEOUT = 8.0
_BODY_CAP = 400
_CHAIN_CAP = 4
_MAX_STATUS = 2
_MAX_PROFILES = 2
_MAX_SITES = 4
# set by _fx_get — true only on definitive host miss (404/401)
_LAST_FX_HARD_MISS = False

_X_HOSTS = frozenset(
    {
        "x.com",
        "twitter.com",
        "mobile.x.com",
        "mobile.twitter.com",
    }
)
_RESERVED = frozenset(
    {
        "i",
        "intent",
        "home",
        "search",
        "share",
        "hashtag",
        "explore",
        "settings",
        "tos",
        "privacy",
    }
)
_STATUS_RE = re.compile(
    r"(?:^|/)(?:statuses?|i/status)/(\d{2,20})(?:/|$)",
    re.IGNORECASE,
)
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def prepare_coin_x(
    coin: dict[str, Any] | None,
    *,
    ledger_path: Path | None = None,
    timeout: float = _FOCUS_TIMEOUT,
) -> dict[str, Any]:
    """
    fetch linked x context onto a copy of coin.

    idempotent when x_prepared and the url set didnt change.
    """
    out = dict(coin or {})
    targets = _collect_targets(out, remaining=max(0.5, float(timeout)))
    fingerprint = _targets_fingerprint(targets)
    if out.get("x_prepared") and out.get("x_fingerprint") == fingerprint:
        return out

    deadline = time.monotonic() + max(1.0, float(timeout))
    posts: list[dict[str, Any]] = []
    profile: dict[str, Any] | None = None
    status_ids: list[str] = []
    handles: list[str] = []
    # posts we keep for site extraction (linked + chain bodies)
    site_posts: list[dict[str, Any]] = []

    seen_in_chain: set[str] = set()
    for kind, value in targets:
        if time.monotonic() >= deadline:
            break
        if kind == "status":
            # already covered as a quote/parent of an earlier linked post
            if value in seen_in_chain:
                continue
            packed = _fetch_status(
                value,
                ledger_path=ledger_path,
                deadline=deadline,
            )
            if not packed:
                continue
            posts.append(
                {
                    "text": packed["text"],
                    "chain": list(packed.get("chain") or []),
                }
            )
            status_ids.append(value)
            seen_in_chain.add(value)
            for ancestor in packed.get("chain_raw") or []:
                if isinstance(ancestor, dict) and ancestor.get("id"):
                    seen_in_chain.add(str(ancestor["id"]))
            author = str(packed.get("author_handle") or "").strip().lstrip("@")
            if author:
                handles.append(author.lower())
            # linked post first for site sourcing
            site_posts.append(
                {
                    "source": "linked in X post",
                    "facets": packed.get("facets") or [],
                    "text": packed.get("raw_text") or packed["text"],
                }
            )
            for ancestor in packed.get("chain_raw") or []:
                if not isinstance(ancestor, dict):
                    continue
                site_posts.append(
                    {
                        "source": "linked in an earlier X post",
                        "facets": ancestor.get("facets") or [],
                        "text": ancestor.get("raw_text") or ancestor.get("text") or "",
                    }
                )
        elif kind == "profile":
            # skip if we already have a post from this account
            if value.lower() in {h.lower() for h in handles}:
                continue
            packed = _fetch_profile(
                value,
                ledger_path=ledger_path,
                deadline=deadline,
            )
            if not packed:
                continue
            profile = packed
            handles.append(value.lower())

    sites = _extract_sites(
        out,
        site_posts,
        deadline=deadline,
    )

    out["x_prepared"] = True
    out["x_fingerprint"] = fingerprint
    out["x_posts"] = posts
    out["x_status_ids"] = status_ids
    out["x_handles"] = handles
    if profile:
        out["x_profile_name"] = profile.get("name") or None
        out["x_profile_handle"] = profile.get("handle") or None
        out["x_profile_bio"] = profile.get("bio") or None
    else:
        out.pop("x_profile_name", None)
        out.pop("x_profile_handle", None)
        out.pop("x_profile_bio", None)
    out["x_sites"] = sites
    return out


def x_card_lines(coin: dict[str, Any] | None) -> list[str]:
    """tweet / chain / profile lines for the opening card."""
    coin = coin if isinstance(coin, dict) else {}
    lines: list[str] = []
    posts = coin.get("x_posts") or []
    if isinstance(posts, list):
        for post in posts:
            if not isinstance(post, dict):
                continue
            chain = post.get("chain") or []
            if isinstance(chain, list):
                for i, body in enumerate(chain):
                    text = _clamp_body(body)
                    if not text:
                        continue
                    note = (
                        "post this one is answering or quoting"
                        if i == len(chain) - 1
                        else "earlier post in that chain"
                    )
                    # oldest first already — nearest gets the answering note
                    # wait: plan says oldest first, then linked tweet last.
                    # nearest to linked post should get "answering or quoting".
                    # so last chain item is nearest → that note; earlier ones
                    # get "earlier post in that chain".
                    lines.append(f"tweet_chain: {text} - {note}")
            text = _clamp_body(post.get("text"))
            if text:
                lines.append(f"tweet: {text} - linked X post")

    # nearest chain body gets the answering note
    lines = _retarget_chain_notes(lines)

    name = str(coin.get("x_profile_name") or "").strip()
    handle = str(coin.get("x_profile_handle") or "").strip().lstrip("@")
    bio = str(coin.get("x_profile_bio") or "").strip()
    if name:
        lines.append(f"x_name: {name} - linked account name")
    if handle:
        lines.append(f"x_handle: @{handle} - linked account handle")
    if bio:
        lines.append(f"x_profile: {_clamp_body(bio)} - linked account bio")
    return lines


def x_site_lines(coin: dict[str, Any] | None) -> list[str]:
    """extra site: lines found inside linked / chain posts."""
    coin = coin if isinstance(coin, dict) else {}
    lines: list[str] = []
    for row in coin.get("x_sites") or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        source = str(row.get("source") or "").strip() or "linked in X post"
        if not url:
            continue
        lines.append(f"site: {url} - {source}")
    return lines


def x_urls_changed(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> bool:
    """true when dex (or anything) added/changed an x url we care about."""
    return _targets_fingerprint(
        _collect_targets(dict(before or {}), remaining=0.0, resolve=False)
    ) != _targets_fingerprint(
        _collect_targets(dict(after or {}), remaining=0.0, resolve=False)
    )


def _retarget_chain_notes(lines: list[str]) -> list[str]:
    """nearest chain body gets the answering note; older ones get earlier."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("tweet_chain:"):
            out.append(lines[i])
            i += 1
            continue
        block: list[str] = []
        while i < len(lines) and lines[i].startswith("tweet_chain:"):
            block.append(lines[i])
            i += 1
        for j, ln in enumerate(block):
            body = ln.split(":", 1)[1]
            # strip old note. tweet text can contain " - ", so only drop a known note
            for old in (
                "post this one is answering or quoting",
                "earlier post in that chain",
            ):
                for sep in (" - ", " — "):
                    suffix = sep + old
                    if body.endswith(suffix):
                        body = body[: -len(suffix)]
                        break
            body = body.strip()
            note = (
                "post this one is answering or quoting"
                if j == len(block) - 1
                else "earlier post in that chain"
            )
            out.append(f"tweet_chain: {body} - {note}")
        if i < len(lines) and lines[i].startswith("tweet:"):
            out.append(lines[i])
            i += 1
    return out


# --- url collect / parse -------------------------------------------------


def _collect_targets(
    coin: dict[str, Any],
    *,
    remaining: float,
    resolve: bool = True,
) -> list[tuple[str, str]]:
    """ordered (kind, id_or_handle) list, capped + deduped."""
    candidates: list[str] = []
    for key in ("twitter", "website", "website_original"):
        raw = str(coin.get(key) or "").strip()
        if raw:
            candidates.append(raw)
    for row in coin.get("extra_links") or []:
        if isinstance(row, dict):
            raw = str(row.get("url") or "").strip()
            if raw:
                candidates.append(raw)

    statuses: list[str] = []
    profiles: list[str] = []
    seen_status: set[str] = set()
    seen_profile: set[str] = set()
    deadline = time.monotonic() + max(0.0, float(remaining))

    for raw in candidates:
        if time.monotonic() >= deadline and resolve:
            break
        url = raw
        host = _raw_host(url)
        # twitter-slot shorteners need a resolve; website already resolved
        if resolve and host == "t.co" and remaining > 0:
            rem = max(0.4, deadline - time.monotonic())
            resolved = resolve_website_url(url, timeout=min(2.0, rem))
            url = resolved.final_url or url
        if not _is_x_url(url):
            continue
        parsed = _parse_x_url(url)
        if not parsed:
            continue
        kind, value = parsed
        if kind == "status":
            if value in seen_status:
                continue
            if len(statuses) >= _MAX_STATUS:
                continue
            seen_status.add(value)
            statuses.append(value)
        elif kind == "profile":
            if value.lower() in seen_profile:
                continue
            if len(profiles) >= _MAX_PROFILES:
                continue
            seen_profile.add(value.lower())
            profiles.append(value)

    # prefer status over profile when both present from same pass
    out: list[tuple[str, str]] = [("status", s) for s in statuses]
    for handle in profiles:
        out.append(("profile", handle))
    return out


def _targets_fingerprint(targets: list[tuple[str, str]]) -> str:
    return "|".join(f"{k}:{v.lower()}" for k, v in targets)


def _is_x_url(url: str) -> bool:
    return _x_host(url) == "x.com"


def _raw_host(url: str) -> str:
    """host as written (for t.co detect before resolve)."""
    text = (url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlsplit(text).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _x_host(url: str) -> str:
    """normalize x/twitter/mobile hosts down to x.com."""
    host = _raw_host(url)
    if host in _X_HOSTS:
        return "x.com"
    return host


def _parse_x_url(url: str) -> tuple[str, str] | None:
    """return ('status', id) or ('profile', handle) or None."""
    text = (url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except Exception:  # noqa: BLE001
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host in {"twitter.com", "mobile.twitter.com", "mobile.x.com"}:
        host = "x.com"
    if host not in {"x.com"}:
        return None
    path = (parts.path or "").strip("/")
    if not path:
        return None
    # communities out of scope
    low = path.lower()
    if low.startswith("i/communities"):
        return None
    m = _STATUS_RE.search("/" + path)
    if m:
        return ("status", m.group(1))
    # /i/status already covered; bare /i/… ignore
    segs = [s for s in path.split("/") if s]
    if not segs:
        return None
    first = segs[0]
    if first.lower() in _RESERVED:
        return None
    if len(segs) == 1 and _HANDLE_RE.match(first):
        return ("profile", first)
    # handle/status/id without the regex catch? already handled
    if len(segs) >= 3 and segs[1].lower() in {"status", "statuses"}:
        sid = segs[2]
        if sid.isdigit() and 2 <= len(sid) <= 20:
            return ("status", sid)
    return None


# --- fxtwitter fetch -----------------------------------------------------


def _fetch_status(
    status_id: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"status:{status_id}"
    hit = x_cache_get(key, ledger_path=ledger_path, kind="status")
    if hit is not None:
        if not hit.get("ok"):
            return None
        payload = hit.get("payload")
        return payload if isinstance(payload, dict) else None

    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return None
    data = _fx_get(f"/2/conversation/{status_id}", timeout=min(_ONE_GET_TIMEOUT, rem))
    if data is None:
        # conversation failed — try bare status
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            return None
        data = _fx_get(f"/2/status/{status_id}", timeout=min(_ONE_GET_TIMEOUT, rem))
    if not isinstance(data, dict):
        if _LAST_FX_HARD_MISS:
            x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None

    status = data.get("status")
    if not isinstance(status, dict) or status.get("type") == "tombstone":
        x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    text = _status_text(status)
    if not text:
        x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None

    chain_raw: list[dict[str, Any]] = []
    thread = data.get("thread")
    if isinstance(thread, list):
        for item in thread:
            if not isinstance(item, dict):
                continue
            if str(item.get("id") or "") == str(status_id):
                continue
            if item.get("type") == "tombstone":
                continue
            body = _status_text(item)
            if not body:
                continue
            chain_raw.append(_pack_raw_status(item, body))

    # nested quote isnt in conversation thread
    quote = status.get("quote")
    quote_pack = _resolve_quote(
        quote,
        ledger_path=ledger_path,
        deadline=deadline,
    )
    if quote_pack:
        # quote ancestors first, then the quoted body
        for anc in quote_pack.get("ancestors") or []:
            if isinstance(anc, dict) and anc.get("text"):
                # avoid dupes
                if not any(
                    str(a.get("id")) == str(anc.get("id")) for a in chain_raw
                ):
                    chain_raw.append(anc)
        q_body = quote_pack.get("text")
        q_id = str(quote_pack.get("id") or "")
        if q_body and not any(str(a.get("id")) == q_id for a in chain_raw):
            chain_raw.append(
                {
                    "id": q_id,
                    "text": q_body,
                    "raw_text": quote_pack.get("raw_text") or q_body,
                    "facets": quote_pack.get("facets") or [],
                }
            )

    # keep nearest N, oldest of those first
    if len(chain_raw) > _CHAIN_CAP:
        chain_raw = chain_raw[-_CHAIN_CAP:]

    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    handle = str(author.get("screen_name") or "").strip()
    packed = {
        "text": text,
        "raw_text": _raw_text_str(status),
        "facets": _url_facets(status),
        "author_handle": handle,
        "chain": [_clamp_body(c.get("text")) for c in chain_raw if c.get("text")],
        "chain_raw": chain_raw,
    }
    packed["chain"] = [c for c in packed["chain"] if c]
    x_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _resolve_quote(
    quote: Any,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    """pull quoted body (+ reply ancestors of the quote) into chain pieces."""
    if not isinstance(quote, dict):
        return None
    qid = str(quote.get("id") or "").strip()
    if quote.get("type") == "tombstone" or not _status_text(quote):
        if not qid:
            return None
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            return None
        # one direct status fetch for tombstone / missing text
        data = _fx_get(f"/2/status/{qid}", timeout=min(_ONE_GET_TIMEOUT, rem))
        status = (data or {}).get("status") if isinstance(data, dict) else None
        if not isinstance(status, dict):
            return None
        text = _status_text(status)
        if not text:
            return None
        return {
            "id": str(status.get("id") or qid),
            "text": text,
            "raw_text": _raw_text_str(status),
            "facets": _url_facets(status),
            "ancestors": [],
        }

    text = _status_text(quote)
    if not text:
        return None
    ancestors: list[dict[str, Any]] = []
    replying = quote.get("replying_to")
    parent_id = None
    if isinstance(replying, dict):
        parent_id = str(replying.get("status") or "").strip() or None
    if parent_id and qid:
        rem = deadline - time.monotonic()
        if rem > 0.4:
            conv = _fx_get(
                f"/2/conversation/{qid}",
                timeout=min(_ONE_GET_TIMEOUT, rem),
            )
            thread = (conv or {}).get("thread") if isinstance(conv, dict) else None
            if isinstance(thread, list):
                for item in thread:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("id") or "") == qid:
                        continue
                    body = _status_text(item)
                    if body:
                        ancestors.append(_pack_raw_status(item, body))
    return {
        "id": qid,
        "text": text,
        "raw_text": _raw_text_str(quote),
        "facets": _url_facets(quote),
        "ancestors": ancestors,
    }


def _fetch_profile(
    handle: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"profile:{handle.lower()}"
    hit = x_cache_get(key, ledger_path=ledger_path, kind="profile")
    if hit is not None:
        if not hit.get("ok"):
            return None
        payload = hit.get("payload")
        return payload if isinstance(payload, dict) else None

    data = _profile_get(handle, deadline=deadline)
    if not isinstance(data, dict):
        # only remember hard misses — timeouts should retry next coin
        if _LAST_FX_HARD_MISS:
            x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    user = data.get("user")
    if not isinstance(user, dict):
        x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    name = str(user.get("name") or "").strip()
    screen = str(user.get("screen_name") or handle).strip().lstrip("@")
    bio = str(user.get("description") or "").strip()
    if not name and not screen and not bio:
        x_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    packed = {"name": name or None, "handle": screen or handle, "bio": bio or None}
    x_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _profile_get(handle: str, *, deadline: float) -> dict[str, Any] | None:
    """
    one profile read, with a timeout retry and a 404 retry.

    a timeout stays uncached. a 404 is cached only after the second 404.
    """
    global _LAST_FX_HARD_MISS
    path = f"/2/profile/{handle}"
    data = _profile_get_once(path, deadline=deadline)
    if isinstance(data, dict):
        return data
    # timeout or dropped connection: one more try if the focus budget is left
    if not _LAST_FX_HARD_MISS:
        data = _profile_get_once(path, deadline=deadline)
        if isinstance(data, dict):
            return data
    # a 404 can be a flake. retry once before we treat it as a real miss
    if _LAST_FX_HARD_MISS:
        data = _profile_get_once(path, deadline=deadline)
        if isinstance(data, dict):
            _LAST_FX_HARD_MISS = False
            return data
        # second miss stays a hard miss so the caller can cache it
        _LAST_FX_HARD_MISS = True
    return None


def _profile_get_once(path: str, *, deadline: float) -> dict[str, Any] | None:
    """single profile GET, capped by the profile timeout and the focus deadline."""
    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return None
    return _fx_get(path, timeout=min(_PROFILE_TIMEOUT, rem))


def _fx_get(path: str, *, timeout: float) -> dict[str, Any] | None:
    """
    return parsed json dict, or None.

    sets _LAST_FX_HARD_MISS when the host answered with a real miss (404/401),
    so callers can cache that. timeouts / connection errors stay uncached.
    """
    global _LAST_FX_HARD_MISS
    _LAST_FX_HARD_MISS = False
    url = _FX + path
    try:
        with httpx.Client(
            headers={"User-Agent": _UA, "Accept": "application/json"},
            timeout=max(0.5, float(timeout)),
            follow_redirects=True,
        ) as client:
            resp = client.get(url)
    except Exception as exc:  # noqa: BLE001
        log.warning("fxtwitter get failed %s: %s", path, exc)
        return None
    if resp.status_code != 200:
        log.warning("fxtwitter %s -> %s", path, resp.status_code)
        # real miss vs temporary — only 404/401 are worth remembering
        _LAST_FX_HARD_MISS = resp.status_code in {401, 404}
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _status_text(status: dict[str, Any]) -> str:
    text = str(status.get("text") or "").strip()
    if text:
        return text
    raw = status.get("raw_text")
    if isinstance(raw, dict):
        return str(raw.get("text") or "").strip()
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _raw_text_str(status: dict[str, Any]) -> str:
    raw = status.get("raw_text")
    if isinstance(raw, dict):
        return str(raw.get("text") or status.get("text") or "").strip()
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return str(status.get("text") or "").strip()


def _url_facets(status: dict[str, Any]) -> list[dict[str, Any]]:
    raw = status.get("raw_text")
    facets = raw.get("facets") if isinstance(raw, dict) else None
    if not isinstance(facets, list):
        return []
    out: list[dict[str, Any]] = []
    for f in facets:
        if isinstance(f, dict) and str(f.get("type") or "").lower() == "url":
            out.append(f)
    return out


def _pack_raw_status(item: dict[str, Any], body: str) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "text": body,
        "raw_text": _raw_text_str(item),
        "facets": _url_facets(item),
    }


def _clamp_body(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # collapse whitespace so the card stays one line
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _BODY_CAP:
        return text[: _BODY_CAP - 1].rstrip() + "…"
    return text


# --- sites inside posts --------------------------------------------------


def _extract_sites(
    coin: dict[str, Any],
    site_posts: list[dict[str, Any]],
    *,
    deadline: float,
) -> list[dict[str, str]]:
    """
    pull type=url facets, resolve, gate, cap.

    linked-post urls first, then earlier-chain urls.
    """
    coin_site = showable_website(coin)
    coin_norm = _norm(coin_site) if coin_site else ""
    seen: set[str] = set()
    if coin_norm:
        seen.add(coin_norm)
    out: list[dict[str, str]] = []

    for post in site_posts:
        if len(out) >= _MAX_SITES:
            break
        source = str(post.get("source") or "linked in X post")
        for cand in _candidate_urls_from_post(post):
            if len(out) >= _MAX_SITES:
                break
            key = _norm(cand)
            if not key or key in seen:
                continue
            rem = deadline - time.monotonic()
            final = cand
            original = cand
            if rem > 0.3:
                resolved = resolve_website_url(cand, timeout=min(2.0, rem))
                final = resolved.final_url or cand
            key = _norm(final)
            if not key or key in seen:
                continue
            if coin_norm and key == coin_norm:
                seen.add(key)
                continue
            if not url_gates_pass(final, coin, original=original):
                seen.add(key)
                continue
            seen.add(key)
            out.append({"url": final, "source": source})
    return out


def _candidate_urls_from_post(post: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for f in post.get("facets") or []:
        if not isinstance(f, dict):
            continue
        if str(f.get("type") or "").lower() != "url":
            continue
        repl = str(f.get("replacement") or "").strip()
        orig = str(f.get("original") or "").strip()
        pick = ""
        if repl.lower().startswith("http"):
            pick = repl
        elif orig.lower().startswith("http"):
            pick = orig
        if pick and pick not in urls:
            urls.append(pick)
    return urls
