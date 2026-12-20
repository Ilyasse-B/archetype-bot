"""
load the cloud model catalog.

the model list lives in config/cloud_models.yaml. copy the example file to create it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from archetype.config import REPO_ROOT

DEFAULT_CATALOG_PATH = REPO_ROOT / "config" / "cloud_models.yaml"


def load_catalog(path: Path | None = None) -> dict[str, Any]:
    """read the catalog. missing file is an error, we should not guess models."""
    use = path or DEFAULT_CATALOG_PATH
    if not use.is_file():
        raise FileNotFoundError(
            f"cloud model catalog missing: {use}. "
            "copy config/cloud_models.example.yaml to config/cloud_models.yaml"
        )
    with use.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("cloud model catalog must be a mapping")
    rotation = data.get("rotation") or []
    if not isinstance(rotation, list) or not rotation:
        raise ValueError("cloud model catalog needs a rotation list")
    return data


def rotation_models(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    """enabled rotation rows, in order."""
    out: list[dict[str, Any]] = []
    for row in catalog.get("rotation") or []:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("id") or "").strip()
        if not model_id:
            continue
        if row.get("enabled") is False:
            continue
        out.append(row)
    if not out:
        raise ValueError("cloud rotation list is empty")
    return out
