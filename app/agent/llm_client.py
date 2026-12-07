"""The only place that calls an LLM: returns validated JSON plus latency and token usage.
With MOCK_LLM=true (the default until a key exists) it returns the caller's deterministic mock, labelled mock=True."""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel, ValidationError

from app.config import settings

log = logging.getLogger(__name__)
_call_count = 0  # running total, reported in logs and /metrics
_count_lock = threading.Lock()  # answers run on worker threads, so the += must not race


class LLMError(Exception):
    """The provider failed or its output didn't match the expected schema."""


@dataclass
class LLMResult:
    """A validated LLM reply with the usage numbers the tracer needs."""

    data: BaseModel
    model: str
    mock: bool
    tokens_in: int
    tokens_out: int
    latency_ms: float


def estimate_tokens(text: str) -> int:
    """Rough token count at about 4 characters per token.
    Only used in mock mode, where no provider reports usage; e.g. estimate_tokens("abcdefgh") == 2."""
    return max(1, len(text) // 4)


def complete_json(system: str, user: str, schema: type[BaseModel], mock: Callable[[], dict],
                  model: str | None = None) -> LLMResult:
    """Ask the LLM for JSON matching `schema` and return it validated, with usage.
    `mock` builds the reply used when MOCK_LLM=true; `model` overrides LLM_MODEL (e.g. the label model)."""
    global _call_count
    start = time.perf_counter()
    if settings.mock_llm:
        if settings.mock_llm_latency_ms:  # blocks the thread exactly as a provider SDK call would
            time.sleep(settings.mock_llm_latency_ms / 1000)
        raw = mock()
        model, tokens_in, tokens_out = "mock", estimate_tokens(system + user), estimate_tokens(json.dumps(raw))
    else:
        raw, model, tokens_in, tokens_out = _call_provider(system, user, model or settings.llm_model)
    try:
        data = schema.model_validate(raw)
    except ValidationError as exc:
        raise LLMError(f"LLM output failed {schema.__name__} validation: {exc.error_count()} errors") from exc
    with _count_lock:
        _call_count += 1
        total = _call_count
    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    log.info(
        "llm_call model=%s mock=%s latency_ms=%.1f tokens_in=%d tokens_out=%d total_calls=%d",
        model, settings.mock_llm, latency_ms, tokens_in, tokens_out, total,
    )
    return LLMResult(data, model, settings.mock_llm, tokens_in, tokens_out, latency_ms)


def _call_provider(system: str, user: str, model: str) -> tuple[dict, str, int, int]:
    """Call the configured provider and return (json, model, tokens_in, tokens_out).
    Not wired yet because the squad has no key; adding OpenAI or Anthropic is a small change here only."""
    raise LLMError("No LLM provider configured yet: set MOCK_LLM=true or add LLM_PROVIDER and LLM_API_KEY to .env")


def call_count() -> int:
    """Total successful LLM calls since the process started (mock calls included).
    Read by /metrics so the cost trend is visible during the demo."""
    return _call_count
