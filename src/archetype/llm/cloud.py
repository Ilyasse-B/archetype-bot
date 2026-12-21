"""
openai-compatible chat for cloud mode.

same bind(format=) / ainvoke(messages) surface as the ollama chat, so the
graph does not need a second call path. thinking stays off.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from archetype.config import Settings
from archetype.llm.cloud_errors import CloudUnavailable
from archetype.llm.cloud_log import append_call, clip
from archetype.llm.cloud_pool import ModelPool

log = logging.getLogger("archetype.llm.cloud")

# schema keywords the provider docs said it accepts. drop the rest so a
# stricter gateway does not 400 the whole think. our parser still checks the reply.
_SCHEMA_KEEP = {
    "type",
    "properties",
    "required",
    "items",
    "enum",
    "anyOf",
    "oneOf",
    "allOf",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minimum",
    "maximum",
    "minLength",
    "$defs",
    "$ref",
    "description",
    "additionalProperties",
}

# one think tries this many times, then gives up
_MAX_ATTEMPTS = 3


def cloud_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """copy a decision schema, keeping only keywords the cloud schema accepts."""
    return _clean(schema)


def _clean(node: Any) -> Any:
    """walk the schema and drop unsupported keys."""
    if isinstance(node, list):
        return [_clean(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, val in node.items():
        if key not in _SCHEMA_KEEP:
            continue
        if key == "properties" and isinstance(val, dict):
            out[key] = {name: _clean(spec) for name, spec in val.items()}
        elif key in ("items", "additionalProperties") and isinstance(val, dict):
            out[key] = _clean(val)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
            out[key] = [_clean(item) for item in val]
        elif key == "$defs" and isinstance(val, dict):
            out[key] = {name: _clean(spec) for name, spec in val.items()}
        else:
            out[key] = val
    return out


def classify_error(status: int, body: str) -> str:
    """
    bucket an http error.

    returns one of: exhausted, rate, moderation, missing, bad_request, auth, server, other.
    """
    low = (body or "").lower()
    if status == 401 or "invalid_api_key" in low:
        return "auth"
    if status == 403 and (
        "freetieronly" in low.replace("_", "").replace(".", "")
        or "free tier" in low
        or "allocationquota.freetieronly" in low
    ):
        return "exhausted"
    if status == 404 or "model_not_found" in low or "model not exist" in low:
        return "missing"
    if status == 400 and (
        "datainspectionfailed" in low.replace("_", "")
        or "data_inspection_failed" in low
    ):
        return "moderation"
    if status == 400:
        return "bad_request"
    if status == 429 or "limit_requests" in low or "throttling" in low:
        # token-quota wording can also show up as 429. treat a clear free-quota
        # line as exhausted, otherwise cool down.
        if "free" in low and "quota" in low:
            return "exhausted"
        return "rate"
    if status >= 500:
        return "server"
    if status == 403:
        return "auth"
    return "other"


def _cloud_key(settings: Settings) -> str:
    """read the cloud key from settings. never log the value."""
    return (settings.cloud_api_key or "").strip()


class CloudChat:
    """one cloud provider. bind() returns a copy that remembers the reply format."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        pool: ModelPool,
        data_dir: Path,
        timeout_sec: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        log_calls: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.pool = pool
        self.data_dir = data_dir
        self.timeout_sec = timeout_sec
        self.transport = transport
        self.log_calls = log_calls
        self.fmt: Any = None
        # set by the loop so each log line can name the coin
        self.mint: str | None = None
        self.call_kind: str = "think"
        self.halted = False
        self.halt_reason = ""
        # filled by the loop so each log line can be placed in a coin session
        self.run_id: str | None = None
        self.session_id: str | None = None
        self.step: int | None = None
        self.phase: str | None = None
        self.round_id: int | None = None
        self.parse_hint: str | None = None
        self._last_call_id: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> "CloudChat":
        """build from settings + the catalog. does not call the network."""
        key = _cloud_key(settings)
        if not key:
            raise CloudUnavailable(
                "cloud mode needs ARCHETYPE_CLOUD_API_KEY",
                fatal=True,
            )
        data_dir = Path(settings.data_dir)
        catalog_path = (
            Path(settings.cloud_catalog_path) if settings.cloud_catalog_path else None
        )
        from archetype.llm.cloud_catalog import load_catalog

        catalog = load_catalog(catalog_path)
        base = (settings.cloud_base_url or "").strip() or str(
            catalog.get("base_url") or ""
        ).strip()
        if not base:
            raise CloudUnavailable(
                "cloud catalog needs a base_url",
                fatal=True,
            )
        pool = ModelPool.from_catalog(catalog_path, data_dir / "cloud_quota.json")
        return cls(
            base_url=base,
            api_key=key,
            pool=pool,
            data_dir=data_dir,
            timeout_sec=float(settings.cloud_request_timeout_sec),
            transport=transport,
            log_calls=bool(settings.cloud_log_calls),
        )

    def bind(self, **kwargs: Any) -> "CloudChat":
        """remember the ollama-style format for the next call."""
        clone = CloudChat(
            base_url=self.base_url,
            api_key=self.api_key,
            pool=self.pool,
            data_dir=self.data_dir,
            timeout_sec=self.timeout_sec,
            transport=self.transport,
            log_calls=self.log_calls,
        )
        clone.fmt = kwargs.get("format")
        clone.mint = self.mint
        clone.call_kind = "thesis" if kwargs.get("format") == "json" else "think"
        clone.halted = self.halted
        clone.halt_reason = self.halt_reason
        clone.run_id = self.run_id
        clone.session_id = self.session_id
        clone.step = self.step
        clone.phase = self.phase
        clone.round_id = self.round_id
        clone.parse_hint = self.parse_hint
        return clone

    def note_parse(self, result: str, error: str = "") -> None:
        """mark the last cloud line with whether the reply was accepted."""
        from archetype.llm.cloud_log import mark_parse

        if not self._last_call_id:
            return
        mark_parse(self.data_dir, self._last_call_id, result, error=error)

    async def ainvoke(self, messages: list[dict[str, str]]) -> Any:
        """send one chat call, rotating or retrying inside this one think."""
        return await asyncio.to_thread(self._invoke_sync, messages)

    def _invoke_sync(self, messages: list[dict[str, str]]) -> Any:
        """blocking call. retries stay inside this think."""
        if self.pool.halted or self.halted:
            raise CloudUnavailable(
                self.pool.halt_reason or self.halt_reason or "cloud models unavailable",
                exhausted=self.pool.all_exhausted(),
                fatal=True,
            )
        last = "cloud call failed"
        moderation_hops = 0
        attempts = 0
        while attempts < _MAX_ATTEMPTS:
            model_id = self.pool.current_id()
            if model_id is None:
                if self.pool.all_exhausted():
                    self._halt("cloud free quota exhausted", exhausted=True)
                    self._log_event("quota", model_id or "", "cloud free quota exhausted")
                    raise CloudUnavailable(
                        "cloud free quota exhausted", exhausted=True
                    )
                wait = self.pool.seconds_until_ready()
                if wait > 0 and attempts + 1 < _MAX_ATTEMPTS:
                    time.sleep(min(wait, 8.0))
                    attempts += 1
                    continue
                raise CloudUnavailable(last or "cloud models cooling down")
            attempts += 1
            try:
                return self._once(model_id, messages)
            except CloudUnavailable:
                raise
            except _CallFailed as exc:
                last = str(exc)
                kind = exc.kind
                if kind == "exhausted":
                    self.pool.mark_exhausted(model_id, last)
                    self._log_event("rotation", model_id, last)
                    # quota end is not a failed retry. try the next model.
                    attempts -= 1
                    continue
                if kind == "missing" or kind == "bad_request":
                    self.pool.mark_disabled(model_id, last)
                    self._log_event("rotation", model_id, last)
                    attempts -= 1
                    continue
                if kind == "auth":
                    self._halt(last, fatal=True)
                    raise CloudUnavailable(last, fatal=True) from exc
                if kind == "moderation":
                    moderation_hops += 1
                    self.pool.cool(model_id, 1.0)
                    self._log_event("moderation", model_id, last)
                    if moderation_hops >= 2:
                        raise CloudUnavailable(
                            "cloud moderation blocked this coin",
                            moderation=True,
                        ) from exc
                    continue
                if kind == "rate":
                    self.pool.cool(model_id, 60.0)
                    self._log_event("rotation", model_id, last)
                    continue
                # server / timeout / other
                if attempts < _MAX_ATTEMPTS:
                    time.sleep(min(2 ** (attempts - 1), 8))
                    continue
                raise CloudUnavailable(last) from exc
        if self.pool.all_exhausted():
            self._halt("cloud free quota exhausted", exhausted=True)
            raise CloudUnavailable("cloud free quota exhausted", exhausted=True)
        raise CloudUnavailable(last)

    def _once(self, model_id: str, messages: list[dict[str, str]]) -> Any:
        """one http call. raises _CallFailed on a bad status."""
        body = self._body(model_id, messages)
        url = self.base_url + "/chat/completions"
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
        }
        t0 = time.perf_counter()
        status = 0
        text = ""
        payload: dict[str, Any] = {}
        request_id = ""
        try:
            with httpx.Client(
                timeout=self.timeout_sec, transport=self.transport
            ) as client:
                resp = client.post(url, json=body, headers=headers)
            status = resp.status_code
            request_id = resp.headers.get("x-request-id") or ""
            text = resp.text or ""
            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001
                payload = {}
        except httpx.TimeoutException as exc:
            self._log(
                model_id,
                messages,
                status=0,
                error="timeout",
                latency=time.perf_counter() - t0,
                request_id="",
            )
            raise _CallFailed("timeout", "server") from exc
        except httpx.HTTPError as exc:
            self._log(
                model_id,
                messages,
                status=0,
                error=clip(str(exc)),
                latency=time.perf_counter() - t0,
                request_id="",
            )
            raise _CallFailed(clip(str(exc)) or "http error", "server") from exc

        latency = time.perf_counter() - t0
        if status != 200:
            kind = classify_error(status, text)
            self._log(
                model_id,
                messages,
                status=status,
                error=clip(text),
                latency=latency,
                request_id=request_id,
                kind=kind,
            )
            raise _CallFailed(clip(text) or f"http {status}", kind)

        choice = {}
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if isinstance(choices, list) and choices:
            choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice, dict) else {}
        if not isinstance(message, dict):
            message = {}
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        usage = payload.get("usage") if isinstance(payload, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        self.pool.note_usage(model_id, usage)
        self._log(
            model_id,
            messages,
            status=status,
            reply=content,
            reasoning=message.get("reasoning_content"),
            finish=choice.get("finish_reason"),
            usage=usage,
            latency=latency,
            request_id=request_id,
        )
        return SimpleNamespace(content=content, tool_calls=[])

    def _body(self, model_id: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        """request body. thinking off. no max_tokens when a schema is set."""
        body: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "temperature": 0.2,
            "enable_thinking": False,
        }
        fmt = self.fmt
        if isinstance(fmt, dict):
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "reply",
                    "strict": True,
                    "schema": cloud_schema(fmt),
                },
            }
        elif fmt == "json":
            body["response_format"] = {"type": "json_object"}
        return body

    def _halt(self, reason: str, *, exhausted: bool = False, fatal: bool = False) -> None:
        """stop further calls from this chat."""
        self.halted = True
        self.halt_reason = reason
        self.pool.halted = True
        self.pool.halt_reason = reason
        log.warning("cloud chat halted: %s", reason)

    def _log(
        self,
        model_id: str,
        messages: list[dict[str, str]],
        *,
        status: int,
        latency: float,
        request_id: str,
        reply: str = "",
        reasoning: Any = None,
        finish: Any = None,
        usage: dict[str, Any] | None = None,
        error: str = "",
        kind: str = "",
    ) -> None:
        """one jsonl line. the authorization header is never included."""
        if not self.log_calls:
            return
        call_id = uuid.uuid4().hex
        self._last_call_id = call_id
        parse = "call failed" if error else "pending"
        if error and ("timeout" in error.lower() or error == "timeout"):
            parse = "timed out"
        record = {
            "ts": time.time(),
            "call_id": call_id,
            "kind": self.call_kind,
            "mint": self.mint,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "step": self.step,
            "phase": self.phase,
            "round_id": self.round_id,
            "provider": "openai_compatible",
            "model": model_id,
            "thinking": False,
            "temperature": 0.2,
            "response_format": (
                "json_schema"
                if isinstance(self.fmt, dict)
                else ("json_object" if self.fmt == "json" else None)
            ),
            "messages": messages,
            "reply": reply,
            "reasoning_content": reasoning,
            "finish_reason": finish,
            "usage": usage or {},
            "latency_sec": round(latency, 3),
            "status": status,
            "request_id": request_id,
            "error": error,
            "error_kind": kind,
            "parse": parse,
        }
        append_call(self.data_dir, record)

    def _log_event(self, kind: str, model_id: str, error: str) -> None:
        """rotation, quota, or moderation. not a think."""
        if not self.log_calls:
            return
        append_call(
            self.data_dir,
            {
                "ts": time.time(),
                "kind": kind,
                "mint": self.mint,
                "run_id": self.run_id,
                "session_id": self.session_id,
                "provider": "openai_compatible",
                "model": model_id,
                "error": error,
            },
        )


class _CallFailed(Exception):
    """internal: one http attempt failed, caller decides whether to retry."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind
