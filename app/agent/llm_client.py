"""The only place that calls an LLM: returns validated JSON plus latency and token usage.
With MOCK_LLM=true (the default until a key exists) it returns the caller's deterministic mock, labelled mock=True."""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import httpx
from pydantic import BaseModel, ValidationError

from app.config import settings

log = logging.getLogger(__name__)
_call_count = 0  # running total, reported in logs and /metrics
_count_lock = threading.Lock()  # answers run on worker threads, so the += must not race
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_RETRY_STATUS = {429, 500, 502, 503, 504}  # worth one retry; anything else fails at once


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
        raw, model, tokens_in, tokens_out = _call_provider(system, user, model or settings.llm_model, schema)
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


def _strict(schema: dict) -> dict:
    """Close every object in a JSON schema so the provider's strict mode accepts it.
    Pydantic already lists every field as required but leaves extra properties open."""
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
    for value in schema.values():
        if isinstance(value, dict):
            _strict(value)
    return schema


def _call_provider(system: str, user: str, model: str, schema: type[BaseModel]) -> tuple[dict, str, int, int]:
    """Call OpenRouter with a strict JSON schema and return (json, model, tokens_in, tokens_out).
    Retries once on a timeout, 429 or 5xx, then raises LLMError so the caller hands off instead of looping."""
    if settings.llm_provider != "openrouter" or not settings.llm_api_key or not model:
        raise LLMError("No LLM provider configured: set LLM_PROVIDER=openrouter, LLM_MODEL and LLM_API_KEY, "
                       "or MOCK_LLM=true")
    body = {
        "model": model, "temperature": 0,
        "max_tokens": 4000,  # a cap, not a target: reasoning models spend hidden tokens before the JSON
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": schema.__name__, "strict": True, "schema": _strict(schema.model_json_schema())}},
        "provider": {"data_collection": "deny"},  # only route to providers that don't store or train on prompts
    }
    if settings.llm_reasoning_effort:
        body["reasoning"] = {"effort": settings.llm_reasoning_effort}
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}
    reply = None
    for attempt in (1, 2):
        try:
            reply = httpx.post(_OPENROUTER_URL, json=body, headers=headers, timeout=settings.llm_timeout_s)
        except httpx.HTTPError as exc:
            log.warning("llm_provider_error attempt=%d error=%s", attempt, type(exc).__name__)
            continue
        if reply.status_code not in _RETRY_STATUS:
            break
        log.warning("llm_provider_status attempt=%d status=%d", attempt, reply.status_code)
        time.sleep(0.5 * attempt)
    if reply is None or reply.status_code != 200:
        raise LLMError(f"LLM provider failed: status={reply.status_code if reply is not None else 'no response'}")
    try:
        payload = reply.json()
        content = payload["choices"][0]["message"]["content"].strip()
        data = json.loads(content.removeprefix("```json").removesuffix("```"))
        usage = payload.get("usage") or {}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise LLMError("LLM provider returned no JSON content") from exc
    return data, payload.get("model", model), int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


def call_count() -> int:
    """Total successful LLM calls since the process started (mock calls included).
    Read by /metrics so the cost trend is visible during the demo."""
    return _call_count
