"""Settings read from the environment (.env) with safe defaults.
Every module imports `settings` from here, so paths, the clock and thresholds live in one place."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
ROOT = Path(__file__).resolve().parent.parent


def _flag(name: str, default: bool) -> bool:
    """Read a true/false environment variable.
    Accepts 1/true/yes (any case), e.g. MOCK_LLM=true -> True."""
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes"}


def _optional_float(name: str) -> float | None:
    """Read an optional number; empty or missing gives None.
    Used for token prices, which stay unknown until a provider is chosen."""
    value = (os.getenv(name) or "").strip()
    return float(value) if value else None


def _path(name: str, default: Path) -> Path:
    """Read a path; relative paths are resolved from the repo root.
    Keeps DB_PATH=data/gri.db working from any working directory."""
    value = Path(os.getenv(name) or default)
    return value if value.is_absolute() else ROOT / value


@dataclass(frozen=True)
class Settings:
    """All runtime settings in one immutable object."""

    db_path: Path = _path("DB_PATH", Path("data/gri.db"))
    docs_dir: Path = _path("DOCS_DIR", Path("data/docs"))
    as_of: date = date.fromisoformat(os.getenv("AS_OF", "2026-12-01"))
    llm_provider: str = os.getenv("LLM_PROVIDER", "").strip().lower()
    llm_model: str = os.getenv("LLM_MODEL", "").strip()  # answers
    llm_label_model: str = os.getenv("LLM_LABEL_MODEL", "").strip()  # cheaper model for labelling; empty = llm_model
    llm_api_key: str = field(default=os.getenv("LLM_API_KEY", "").strip(), repr=False)  # never logged or printed
    # Mock when asked to, or when no key is configured (DESIGN.md section 13), so a missing key never crashes the demo.
    mock_llm: bool = _flag("MOCK_LLM", True) or not os.getenv("LLM_API_KEY", "").strip()
    llm_timeout_s: float = float(os.getenv("LLM_TIMEOUT_S", "10"))
    llm_reasoning_effort: str = os.getenv("LLM_REASONING_EFFORT", "").strip()  # e.g. low; empty = provider default
    # Capacity tests only: mock replies wait this long, like a real provider call (0 = instant).
    mock_llm_latency_ms: int = int(os.getenv("MOCK_LLM_LATENCY_MS", "0"))
    price_in_per_m: float | None = _optional_float("PRICE_IN_PER_M")
    price_out_per_m: float | None = _optional_float("PRICE_OUT_PER_M")
    cost_per_rt_usd: float = float(os.getenv("COST_PER_RT_USD", "0.01"))  # assumption, see DESIGN.md BR9
    analyst_capacity: int = int(os.getenv("ANALYST_CAPACITY", "10"))
    top_k: int = int(os.getenv("TOP_K", "5"))
    silver_nights: int = 8
    gold_nights: int = 20


settings = Settings()
