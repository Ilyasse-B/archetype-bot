"""
which cloud model is answering, and how much free quota we think is left.

one model at a time. when it is done we move to the next. counters survive a restart.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from archetype.llm.cloud_catalog import load_catalog, rotation_models

log = logging.getLogger("archetype.llm.cloud")

class ModelPool:
    """ordered models, cooldown, exhausted flags, token counters."""

    def __init__(
        self,
        models: list[dict[str, Any]],
        state_path: Path,
    ) -> None:
        self.models = models
        self.state_path = state_path
        self.index = 0
        # set when the key is bad or every model is done. survives bind().
        self.halted = False
        self.halt_reason = ""
        # model id -> state dict
        self.state: dict[str, dict[str, Any]] = {}
        for row in models:
            mid = str(row["id"])
            self.state[mid] = {
                "used": 0,
                "exhausted": False,
                "disabled": False,
                "cooldown_until": 0.0,
                "calls": 0,
                "errors": 0,
            }
        self._load()

    @classmethod
    def from_catalog(cls, catalog_path: Path | None, state_path: Path) -> "ModelPool":
        """build the pool from the yaml catalog."""
        catalog = load_catalog(catalog_path)
        return cls(rotation_models(catalog), state_path)

    def current_id(self) -> str | None:
        """
        model we should call now.

        stay on the current one while it still has quota. if it is only cooling
        down, a later model may answer this call. when the cooldown ends we
        come back to the earlier model.
        """
        self._advance_past_done()
        if self.index >= len(self.models):
            return None
        now = time.time()
        for row in self.models[self.index :]:
            mid = str(row["id"])
            st = self.state[mid]
            if st["exhausted"] or st["disabled"]:
                continue
            if float(st["cooldown_until"] or 0) > now:
                continue
            return mid
        return None

    def model_row(self, model_id: str) -> dict[str, Any]:
        """catalog row for this id."""
        for row in self.models:
            if str(row["id"]) == model_id:
                return row
        raise KeyError(model_id)

    def all_exhausted(self) -> bool:
        """true when every rotation model is used up or disabled."""
        for row in self.models:
            st = self.state[str(row["id"])]
            if not st["exhausted"] and not st["disabled"]:
                return False
        return True

    def any_cooling(self) -> bool:
        """true when some model could answer after its cooldown."""
        now = time.time()
        for row in self.models:
            st = self.state[str(row["id"])]
            if st["exhausted"] or st["disabled"]:
                continue
            if float(st["cooldown_until"] or 0) > now:
                return True
        return False

    def seconds_until_ready(self) -> float:
        """how long until the soonest cooling model can be tried. 0 if one is ready."""
        if self.current_id() is not None:
            return 0.0
        now = time.time()
        waits: list[float] = []
        for row in self.models:
            st = self.state[str(row["id"])]
            if st["exhausted"] or st["disabled"]:
                continue
            left = float(st["cooldown_until"] or 0) - now
            if left > 0:
                waits.append(left)
        if not waits:
            return 0.0
        return max(0.0, min(waits))

    def note_usage(self, model_id: str, usage: dict[str, Any] | None) -> None:
        """add this reply's tokens. the provider error is what marks a model done."""
        st = self.state[model_id]
        total = 0
        if isinstance(usage, dict):
            total = int(usage.get("total_tokens") or 0)
            if total <= 0:
                total = int(usage.get("prompt_tokens") or 0) + int(
                    usage.get("completion_tokens") or 0
                )
        st["used"] = int(st["used"]) + max(0, total)
        st["calls"] = int(st["calls"]) + 1
        self._save()

    def mark_exhausted(self, model_id: str, reason: str) -> None:
        """provider said the free quota is gone."""
        st = self.state[model_id]
        st["exhausted"] = True
        st["errors"] = int(st["errors"]) + 1
        log.info("cloud model %s exhausted (%s)", model_id, reason)
        self._advance_past_done()
        self._save()

    def mark_disabled(self, model_id: str, reason: str) -> None:
        """bad model id or a config error. skip it for the rest of the run."""
        st = self.state[model_id]
        st["disabled"] = True
        st["errors"] = int(st["errors"]) + 1
        log.warning("cloud model %s disabled (%s)", model_id, reason)
        self._advance_past_done()
        self._save()

    def cool(self, model_id: str, seconds: float) -> None:
        """pause this model. the next call may use a later model."""
        st = self.state[model_id]
        st["cooldown_until"] = time.time() + max(0.0, seconds)
        st["errors"] = int(st["errors"]) + 1
        self._save()

    def next_after(self, model_id: str) -> str | None:
        """the next model in order that is not done, ignoring cooldown."""
        seen = False
        for row in self.models:
            mid = str(row["id"])
            if mid == model_id:
                seen = True
                continue
            if not seen:
                continue
            st = self.state[mid]
            if not st["exhausted"] and not st["disabled"]:
                return mid
        return None

    def snapshot(self) -> dict[str, Any]:
        """status for the loop api. no secrets."""
        models = []
        for row in self.models:
            mid = str(row["id"])
            st = self.state[mid]
            models.append(
                {
                    "id": mid,
                    "used": int(st["used"]),
                    "exhausted": bool(st["exhausted"]),
                    "disabled": bool(st["disabled"]),
                }
            )
        return {
            "current": self.current_id(),
            "exhausted": self.all_exhausted(),
            "models": models,
        }

    def _advance_past_done(self) -> None:
        """stay on the current model until it is exhausted or disabled."""
        while self.index < len(self.models):
            mid = str(self.models[self.index]["id"])
            st = self.state[mid]
            if st["exhausted"] or st["disabled"]:
                self.index += 1
                continue
            break

    def _load(self) -> None:
        """restore counters. unknown models in the file are ignored."""
        if not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            log.warning("cloud quota file unreadable, starting from the catalog seed")
            return
        saved = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(saved, dict):
            return
        for mid, st in self.state.items():
            prev = saved.get(mid)
            if not isinstance(prev, dict):
                continue
            st["used"] = int(prev.get("used") or st["used"])
            st["exhausted"] = bool(prev.get("exhausted"))
            st["disabled"] = bool(prev.get("disabled"))
            st["calls"] = int(prev.get("calls") or 0)
            st["errors"] = int(prev.get("errors") or 0)
            # cooldown is only for this process
            st["cooldown_until"] = 0.0
        if isinstance(raw, dict) and isinstance(raw.get("index"), int):
            self.index = max(0, min(int(raw["index"]), len(self.models)))
        self._advance_past_done()

    def _save(self) -> None:
        """write counters. a failed write is logged, not raised."""
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "index": self.index,
                "models": self.state,
            }
            self.state_path.write_text(
                json.dumps(payload, indent=2), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            log.warning("cloud quota file not saved", exc_info=True)
