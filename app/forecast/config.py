"""Configuration and paths for D1 forecasting."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.config import settings

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = Path(__file__).with_name("forecast_config.yaml")


@dataclass(frozen=True)
class Paths:
    db: Path
    artifacts: Path
    public_csv: Path


@lru_cache(maxsize=1)
def load_config() -> dict[str, Any]:
    """Read the forecasting assumptions once per process.
    Batch jobs and recommendation rules share these values."""
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def as_of() -> date:
    """Return the platform snapshot date.
    D1 starts its forecast on the same day as D2 availability."""
    return settings.as_of


def paths() -> Paths:
    """Locate the catalog, artifact bundle and historical experiment input.
    The shared database path follows the platform DB_PATH setting."""
    cfg = load_config()
    db = settings.db_path
    art = Path(os.environ.get("GRI_FORECAST_ARTIFACTS", REPO_ROOT / "private_data" / "forecast"))
    public = REPO_ROOT / cfg["public"]["path"]
    return Paths(db=db, artifacts=art, public_csv=public)


def serving_bundle() -> Path:
    """Resolve the selected artifact bundle for requests and the release gate.
    A deployment may point at a specific candidate or at a root with a published pointer."""
    root = paths().artifacts
    for pointer in (root / "current.json", root / "smoke.json"):
        if not pointer.exists():
            continue
        version = json.loads(pointer.read_text(encoding="utf-8"))["version"]
        if not isinstance(version, str) or Path(version).name != version or version in {"", ".", ".."}:
            raise ValueError("Invalid forecast bundle version")
        return root / "runs" / version
    return root
