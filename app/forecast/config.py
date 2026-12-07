"""Configuration and paths for D1 forecasting."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = Path(__file__).with_name("forecast_config.yaml")


@dataclass(frozen=True)
class Paths:
    db: Path
    artifacts: Path
    public_csv: Path


@lru_cache(maxsize=1)
def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def as_of() -> date:
    return date.fromisoformat(os.environ.get("GRI_AS_OF", load_config()["as_of"]))


def paths() -> Paths:
    cfg = load_config()
    db = Path(os.environ.get("GRI_DB", REPO_ROOT / "data" / "gri.db"))
    art = Path(os.environ.get("GRI_FORECAST_ARTIFACTS", REPO_ROOT / "artifacts" / "forecast"))
    public = REPO_ROOT / cfg["public"]["path"]
    return Paths(db=db, artifacts=art, public_csv=public)
