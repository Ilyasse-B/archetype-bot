"""
fed youtube / tiktok / instagram coin-card context.

same focus path as the x card. youtube uses the official data api.
tiktok and instagram posts use the public atmosphere host.
instagram profile links are left unread.
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from archetype.config import get_settings
from archetype.tools.social_cache import social_cache_get, social_cache_put

log = logging.getLogger("archetype.tools.social_context")

_UA = "Mozilla/5.0 (compatible; ArchetypeBot/0.1; +https://localhost)"
_YT = "https://www.googleapis.com/youtube/v3"
_ATMO = "https://api.atmosphere.tools"
_FOCUS_TIMEOUT = 12.0
_ONE_GET_TIMEOUT = 6.0
_BODY_CAP = 400

_YT_HOSTS = frozenset({"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
_TT_HOSTS = frozenset({"tiktok.com", "vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com"})
_IG_HOSTS = frozenset({"instagram.com"})

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TT_VIDEO_RE = re.compile(r"/(?:video|photo)/(\d{5,25})")
_IG_POST_RE = re.compile(
    r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,20})",
    re.IGNORECASE,
)


def prepare_coin_socials(
    coin: dict[str, Any] | None,
    *,
    ledger_path: Path | None = None,
    timeout: float = _FOCUS_TIMEOUT,
) -> dict[str, Any]:
    """
    fetch linked youtube / tiktok / instagram text onto a copy of coin.

    a miss leaves the matching lines off. focus still continues.
    """
    out = dict(coin or {})
    targets = collect_social_targets(out)
    fingerprint = social_fingerprint(targets)
    if out.get("social_prepared") and out.get("social_fingerprint") == fingerprint:
        return out

    deadline = time.monotonic() + max(1.0, float(timeout))
    videos: list[dict[str, Any]] = []
    channels: list[dict[str, Any]] = []
    tiktoks: list[dict[str, Any]] = []
    instagrams: list[dict[str, Any]] = []
    seen_channels: set[str] = set()
    video_authors: set[str] = set()

    for kind, value in targets:
        if time.monotonic() >= deadline:
            break
        if kind == "yt_video":
            packed = _fetch_youtube_video(value, ledger_path=ledger_path, deadline=deadline)
            if not packed:
                continue
            videos.append(packed)
            channel_id = str(packed.get("channel_id") or "").strip()
            if channel_id and channel_id not in seen_channels:
                ch = _fetch_youtube_channel(
                    channel_id,
                    by="id",
                    ledger_path=ledger_path,
                    deadline=deadline,
                )
                if ch:
                    channels.append(ch)
                    seen_channels.add(channel_id)
        elif kind == "yt_channel":
            if value.lower() in seen_channels:
                continue
            if value.startswith("UC"):
                by = "id"
            elif value.startswith("user:"):
                by = "user"
            else:
                by = "handle"
            packed = _fetch_youtube_channel(
                value,
                by=by,
                ledger_path=ledger_path,
                deadline=deadline,
            )
            if packed:
                channels.append(packed)
                seen_channels.add(str(packed.get("id") or value).lower())
                seen_channels.add(value.lower())
        elif kind == "tt_video":
            packed = _fetch_tiktok_video(value, ledger_path=ledger_path, deadline=deadline)
            if not packed:
                continue
            tiktoks.append(packed)
            handle = str(packed.get("author_handle") or "").strip().lstrip("@").lower()
            if handle:
                video_authors.add(handle)
        elif kind == "tt_profile":
            handle = value.lower()
            # video read already brought the author. skip the extra profile call
            if handle in video_authors:
                continue
            packed = _fetch_tiktok_profile(value, ledger_path=ledger_path, deadline=deadline)
            if packed:
                tiktoks.append(packed)
        elif kind == "ig_post":
            packed = _fetch_instagram_post(value, ledger_path=ledger_path, deadline=deadline)
            if packed:
                instagrams.append(packed)

    out["social_prepared"] = True
    out["social_fingerprint"] = fingerprint
    out["yt_videos"] = videos
    out["yt_channels"] = channels
    out["tiktoks"] = tiktoks
    out["instagrams"] = instagrams
    return out


def social_urls_changed(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> bool:
    """true when a later fill added or changed a youtube / tiktok / instagram url."""
    return social_fingerprint(collect_social_targets(dict(before or {}))) != social_fingerprint(
        collect_social_targets(dict(after or {}))
    )


def social_fingerprint(targets: list[tuple[str, str]]) -> str:
    """stable id for the social url set."""
    return "|".join(f"{kind}:{value.lower()}" for kind, value in targets)


def collect_social_targets(coin: dict[str, Any]) -> list[tuple[str, str]]:
    """ordered social targets from the twitter slot, website slots, and extra links."""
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

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in candidates:
        parsed = parse_social_url(raw)
        if not parsed:
            continue
        kind, value = parsed
        mark = f"{kind}:{value.lower()}"
        if mark in seen:
            continue
        seen.add(mark)
        out.append((kind, value))
    return out


def parse_social_url(url: str) -> tuple[str, str] | None:
    """
    classify one url.

    returns yt_video, yt_channel, tt_video, tt_profile, or ig_post.
    instagram profiles and youtube /c/ urls return none.
    """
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
    path = parts.path or ""

    if host in _YT_HOSTS or host.endswith(".youtube.com"):
        return _parse_youtube(host, path, parts.query)
    if host in _TT_HOSTS or host.endswith(".tiktok.com"):
        return _parse_tiktok(host, path, text)
    if host in _IG_HOSTS or host.endswith(".instagram.com"):
        return _parse_instagram(path)
    return None


def social_card_lines(coin: dict[str, Any] | None) -> list[str]:
    """youtube / tiktok / instagram lines for the opening card."""
    coin = coin if isinstance(coin, dict) else {}
    lines: list[str] = []
    for video in coin.get("yt_videos") or []:
        if isinstance(video, dict):
            lines.extend(_youtube_video_lines(video))
    for channel in coin.get("yt_channels") or []:
        if isinstance(channel, dict):
            lines.extend(_youtube_channel_lines(channel))
    for row in coin.get("tiktoks") or []:
        if isinstance(row, dict):
            lines.extend(_tiktok_lines(row))
    for row in coin.get("instagrams") or []:
        if isinstance(row, dict):
            lines.extend(_instagram_lines(row))
    return lines


def blank_card_value(value: Any) -> bool:
    """true when a card value should stay off the prompt."""
    if value is None:
        return True
    if isinstance(value, (list, tuple)):
        return not any(not blank_card_value(item) for item in value)
    text = str(value).strip()
    if not text:
        return True
    return text.lower() in {"none", "null", "n/a", "[]", "-"}


def _parse_youtube(host: str, path: str, query: str) -> tuple[str, str] | None:
    """video id or channel handle / id. /c/ custom urls stay unread."""
    segs = [s for s in path.split("/") if s]
    if host == "youtu.be" and segs and _YT_ID_RE.match(segs[0]):
        return ("yt_video", segs[0])
    qs = parse_qs(query or "")
    vid = (qs.get("v") or [""])[0]
    if _YT_ID_RE.match(vid):
        return ("yt_video", vid)
    if len(segs) >= 2 and segs[0].lower() in {"shorts", "embed", "live", "v"}:
        if _YT_ID_RE.match(segs[1]):
            return ("yt_video", segs[1])
    if segs and segs[0].startswith("@"):
        handle = segs[0][1:]
        if handle:
            return ("yt_channel", handle)
    if len(segs) >= 2 and segs[0].lower() == "channel" and segs[1].startswith("UC"):
        return ("yt_channel", segs[1])
    if len(segs) >= 2 and segs[0].lower() == "user" and segs[1]:
        return ("yt_channel", "user:" + segs[1])
    # /c/custom has no direct channels.list filter
    return None


def _parse_tiktok(host: str, path: str, full: str) -> tuple[str, str] | None:
    """video id, short link, or profile handle."""
    m = _TT_VIDEO_RE.search(path)
    if m:
        return ("tt_video", m.group(1))
    segs = [s for s in path.split("/") if s]
    if host in {"vm.tiktok.com", "vt.tiktok.com"} and segs:
        return ("tt_video", full)
    if segs and segs[0].lower() == "t" and len(segs) >= 2:
        return ("tt_video", full)
    if segs and segs[0].startswith("@"):
        handle = segs[0][1:]
        if handle and (len(segs) == 1 or segs[1].lower() not in {"video", "photo"}):
            return ("tt_profile", handle)
    return None


def _parse_instagram(path: str) -> tuple[str, str] | None:
    """post / reel / tv shortcode only. profile urls stay unread."""
    m = _IG_POST_RE.search(path)
    if m:
        return ("ig_post", m.group(1))
    return None


def _youtube_video_lines(video: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    _add(lines, "yt_title", _clamp(video.get("title")), "linked YouTube video title")
    _add(lines, "yt_description", _clamp(video.get("description")), "linked YouTube video description")
    _add(lines, "yt_published", video.get("published_at"), "when the linked YouTube video was published")
    _add(lines, "yt_channel", video.get("channel_title"), "channel that posted the linked YouTube video")
    _add(lines, "yt_tags", _join(video.get("tags")), "tags on the linked YouTube video")
    _add(lines, "yt_captions", video.get("caption"), "whether the linked YouTube video has captions")
    _add(lines, "yt_views", video.get("views"), "view count on the linked YouTube video")
    _add(lines, "yt_likes", video.get("likes"), "like count on the linked YouTube video")
    _add(lines, "yt_comments", video.get("comments"), "comment count on the linked YouTube video")
    _add(lines, "yt_topics", _join(video.get("topics")), "topic labels on the linked YouTube video")
    return lines


def _youtube_channel_lines(channel: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    created = channel.get("published_at")
    if str(created or "").startswith("1970-01-01"):
        created = None
    _add(lines, "yt_channel_name", _clamp(channel.get("title")), "linked YouTube channel name")
    _add(
        lines,
        "yt_channel_description",
        _clamp(channel.get("description")),
        "linked YouTube channel description",
    )
    _add(lines, "yt_channel_created", created, "when the linked YouTube channel was created")
    _add(lines, "yt_channel_country", channel.get("country"), "country listed on the linked YouTube channel")
    _add(lines, "yt_subscribers", channel.get("subscribers"), "subscriber count on the linked YouTube channel")
    _add(lines, "yt_channel_views", channel.get("views"), "total views on the linked YouTube channel")
    _add(lines, "yt_channel_videos", channel.get("video_count"), "public video count on the linked YouTube channel")
    _add(lines, "yt_channel_topics", _join(channel.get("topics")), "topic labels on the linked YouTube channel")
    return lines


def _tiktok_lines(row: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if row.get("kind") == "video":
        _add(lines, "tt_text", _clamp(row.get("text")), "linked TikTok video caption")
        _add(lines, "tt_posted", row.get("created_at"), "when the linked TikTok video was posted")
        _add(lines, "tt_likes", row.get("likes"), "like count on the linked TikTok video")
        _add(lines, "tt_reposts", row.get("reposts"), "repost count on the linked TikTok video")
        _add(lines, "tt_replies", row.get("replies"), "reply count on the linked TikTok video")
        _add(lines, "tt_views", row.get("views"), "view count on the linked TikTok video")
        _add(lines, "tt_author_name", row.get("author_name"), "TikTok account name on the linked video")
        _add(lines, "tt_author_handle", _handle(row.get("author_handle")), "TikTok account handle on the linked video")
        _add(lines, "tt_author_bio", _clamp(row.get("author_bio")), "TikTok account bio on the linked video")
        _add(lines, "tt_author_followers", row.get("author_followers"), "follower count on the TikTok account from the linked video")
        _add(lines, "tt_author_joined", row.get("author_joined"), "when the TikTok account on the linked video joined")
        return lines
    _add(lines, "tt_name", row.get("name"), "linked TikTok account name")
    _add(lines, "tt_handle", _handle(row.get("handle")), "linked TikTok account handle")
    _add(lines, "tt_bio", _clamp(row.get("description")), "linked TikTok account bio")
    _add(lines, "tt_followers", row.get("followers"), "follower count on the linked TikTok account")
    _add(lines, "tt_following", row.get("following"), "following count on the linked TikTok account")
    _add(lines, "tt_posts", row.get("media_count"), "post count on the linked TikTok account")
    _add(lines, "tt_likes", row.get("likes"), "like count on the linked TikTok account")
    _add(lines, "tt_joined", row.get("joined"), "when the linked TikTok account joined")
    _add(lines, "tt_website", row.get("website"), "website listed on the linked TikTok account")
    _add(lines, "tt_location", row.get("location"), "location listed on the linked TikTok account")
    return lines


def _instagram_lines(row: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    _add(lines, "ig_text", _clamp(row.get("text")), "linked Instagram post caption")
    _add(lines, "ig_posted", row.get("created_at"), "when the linked Instagram post was published")
    _add(lines, "ig_likes", row.get("likes"), "like count on the linked Instagram post")
    _add(lines, "ig_replies", row.get("replies"), "reply count on the linked Instagram post")
    _add(lines, "ig_reposts", row.get("reposts"), "repost count on the linked Instagram post")
    _add(lines, "ig_name", row.get("author_name"), "Instagram account name on the linked post")
    _add(lines, "ig_handle", _handle(row.get("author_handle")), "Instagram account handle on the linked post")
    return lines


def _add(lines: list[str], key: str, value: Any, note: str) -> None:
    if blank_card_value(value):
        return
    lines.append(f"{key}: {str(value).strip()} - {note}")


def _clamp(value: Any) -> str | None:
    # card lines are one line each, so fold breaks in descriptions and captions
    text = " ".join(str(value or "").split())
    if not text:
        return None
    if len(text) <= _BODY_CAP:
        return text
    return text[: _BODY_CAP - 1].rstrip() + "…"


def _join(value: Any) -> str | None:
    if not isinstance(value, list):
        return None
    parts = [str(item).strip() for item in value if not blank_card_value(item)]
    return ", ".join(parts) if parts else None


def _handle(value: Any) -> str | None:
    text = str(value or "").strip().lstrip("@")
    return f"@{text}" if text else None


def _topic_labels(urls: Any) -> list[str]:
    """wikipedia topic urls → short labels."""
    if not isinstance(urls, list):
        return []
    out: list[str] = []
    for raw in urls:
        text = str(raw or "").strip()
        if not text:
            continue
        tail = text.rstrip("/").rsplit("/", 1)[-1]
        label = tail.replace("_", " ").strip()
        if label and label not in out:
            out.append(label)
    return out


def _cache_hit(key: str, *, ledger_path: Path | None, kind: str) -> dict[str, Any] | None | bool:
    """
    cached payload, or False when the caller should fetch.

    a cached miss returns None.
    """
    hit = social_cache_get(key, ledger_path=ledger_path, kind=kind)
    if hit is None:
        return False
    if not hit.get("ok"):
        return None
    payload = hit.get("payload")
    return payload if isinstance(payload, dict) else None


def _fetch_youtube_video(
    video_id: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"yt:video:{video_id}"
    cached = _cache_hit(key, ledger_path=ledger_path, kind="post")
    if cached is not False:
        return cached if isinstance(cached, dict) else None
    api_key = (get_settings().youtube_api_key or "").strip()
    if not api_key:
        log.info("youtube video skipped, no api key")
        return None
    data = _yt_get(
        "/videos",
        {
            "part": "snippet,contentDetails,statistics,topicDetails",
            "id": video_id,
            "key": api_key,
        },
        deadline=deadline,
    )
    items = (data or {}).get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        if data is not None:
            social_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    item = items[0]
    sn = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
    cd = item.get("contentDetails") if isinstance(item.get("contentDetails"), dict) else {}
    stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
    topics = item.get("topicDetails") if isinstance(item.get("topicDetails"), dict) else {}
    packed = {
        "id": video_id,
        "channel_id": sn.get("channelId"),
        "title": sn.get("title"),
        "description": sn.get("description"),
        "published_at": sn.get("publishedAt"),
        "channel_title": sn.get("channelTitle"),
        "tags": sn.get("tags") if isinstance(sn.get("tags"), list) else [],
        "caption": cd.get("caption"),
        "views": stats.get("viewCount"),
        "likes": stats.get("likeCount"),
        "comments": stats.get("commentCount"),
        "topics": _topic_labels(topics.get("topicCategories")),
    }
    social_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _fetch_youtube_channel(
    value: str,
    *,
    by: str,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"yt:channel:{by}:{value.lower()}"
    cached = _cache_hit(key, ledger_path=ledger_path, kind="profile")
    if cached is not False:
        return cached if isinstance(cached, dict) else None
    api_key = (get_settings().youtube_api_key or "").strip()
    if not api_key:
        log.info("youtube channel skipped, no api key")
        return None
    params: dict[str, str] = {
        "part": "snippet,statistics,topicDetails",
        "key": api_key,
    }
    if by == "id" or value.startswith("UC"):
        params["id"] = value
    elif value.startswith("user:"):
        params["forUsername"] = value.split(":", 1)[1]
    else:
        params["forHandle"] = value.lstrip("@")
    data = _yt_get("/channels", params, deadline=deadline)
    items = (data or {}).get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        if data is not None:
            social_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    item = items[0]
    sn = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
    stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
    topics = item.get("topicDetails") if isinstance(item.get("topicDetails"), dict) else {}
    packed = {
        "id": item.get("id"),
        "title": sn.get("title"),
        "description": sn.get("description"),
        "published_at": sn.get("publishedAt"),
        "country": sn.get("country"),
        "subscribers": stats.get("subscriberCount"),
        "views": stats.get("viewCount"),
        "video_count": stats.get("videoCount"),
        "topics": _topic_labels(topics.get("topicCategories")),
    }
    social_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _fetch_tiktok_profile(
    handle: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"tt:profile:{handle.lower()}"
    cached = _cache_hit(key, ledger_path=ledger_path, kind="profile")
    if cached is not False:
        return cached if isinstance(cached, dict) else None
    data = _atmo_get(f"/2/tiktok/profile/{quote(handle)}", deadline=deadline)
    user = (data or {}).get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        if data is not None or _ATMO_HARD_MISS:
            social_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    packed = {
        "kind": "profile",
        "name": user.get("name"),
        "handle": str(user.get("screen_name") or handle).lstrip("@"),
        "description": user.get("description"),
        "followers": user.get("followers"),
        "following": user.get("following"),
        "media_count": user.get("media_count"),
        "likes": user.get("likes"),
        "joined": user.get("joined"),
        "website": user.get("website"),
        "location": user.get("location"),
    }
    social_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _fetch_tiktok_video(
    video_id: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"tt:video:{video_id}"
    cached = _cache_hit(key, ledger_path=ledger_path, kind="post")
    if cached is not False:
        return cached if isinstance(cached, dict) else None
    data = _atmo_get(f"/2/tiktok/status/{quote(video_id, safe='')}", deadline=deadline)
    status = (data or {}).get("status") if isinstance(data, dict) else None
    if not isinstance(status, dict):
        if data is not None or _ATMO_HARD_MISS:
            social_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    packed = {
        "kind": "video",
        "text": status.get("text"),
        "created_at": status.get("created_at"),
        "likes": status.get("likes"),
        "reposts": status.get("reposts"),
        "replies": status.get("replies"),
        "views": status.get("views"),
        "author_name": author.get("name"),
        "author_handle": str(author.get("screen_name") or "").lstrip("@"),
        "author_bio": author.get("description"),
        "author_followers": author.get("followers"),
        "author_joined": author.get("joined"),
    }
    social_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _fetch_instagram_post(
    shortcode: str,
    *,
    ledger_path: Path | None,
    deadline: float,
) -> dict[str, Any] | None:
    key = f"ig:post:{shortcode}"
    cached = _cache_hit(key, ledger_path=ledger_path, kind="post")
    if cached is not False:
        return cached if isinstance(cached, dict) else None
    data = _atmo_get(f"/2/instagram/status/{quote(shortcode)}", deadline=deadline)
    status = (data or {}).get("status") if isinstance(data, dict) else None
    if not isinstance(status, dict):
        if data is not None or _ATMO_HARD_MISS:
            social_cache_put(key, None, ok=False, ledger_path=ledger_path)
        return None
    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    packed = {
        "text": status.get("text"),
        "created_at": status.get("created_at"),
        "likes": status.get("likes"),
        "replies": status.get("replies"),
        "reposts": status.get("reposts"),
        "author_name": author.get("name"),
        "author_handle": str(author.get("screen_name") or "").lstrip("@"),
    }
    social_cache_put(key, packed, ok=True, ledger_path=ledger_path)
    return packed


def _yt_get(path: str, params: dict[str, str], *, deadline: float) -> dict[str, Any] | None:
    """youtube GET. never logs the key or the full url."""
    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return None
    try:
        with httpx.Client(
            headers={"User-Agent": _UA, "Accept": "application/json"},
            timeout=max(0.5, min(_ONE_GET_TIMEOUT, rem)),
            follow_redirects=True,
        ) as client:
            resp = client.get(_YT + path, params=params)
    except Exception as exc:  # noqa: BLE001
        log.warning("youtube get failed %s: %s", path, exc)
        return None
    if resp.status_code != 200:
        log.warning("youtube %s -> %s", path, resp.status_code)
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


_ATMO_HARD_MISS = False


def _atmo_get(path: str, *, deadline: float) -> dict[str, Any] | None:
    """atmosphere GET. 404 is a hard miss. timeouts stay uncached."""
    global _ATMO_HARD_MISS
    _ATMO_HARD_MISS = False
    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return None
    try:
        with httpx.Client(
            headers={"User-Agent": _UA, "Accept": "application/json"},
            timeout=max(0.5, min(_ONE_GET_TIMEOUT, rem)),
            follow_redirects=True,
        ) as client:
            resp = client.get(_ATMO + path)
    except Exception as exc:  # noqa: BLE001
        log.warning("atmosphere get failed %s: %s", path, exc)
        return None
    if resp.status_code != 200:
        log.warning("atmosphere %s -> %s", path.split("?")[0], resp.status_code)
        _ATMO_HARD_MISS = resp.status_code in {401, 404}
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None
