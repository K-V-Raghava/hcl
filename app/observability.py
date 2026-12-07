"""Per-request tracing (stage latencies, LLM usage, estimated cost) and in-memory metrics.
The concierge fills a Tracer per question; the API serves METRICS.summary() at /metrics."""
from __future__ import annotations

import json
import logging
import math
import resource
import sys
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from typing import Iterator

from app.config import settings
from app.schemas import Trace

log = logging.getLogger("trace")


def estimate_cost(tokens_in: int, tokens_out: int) -> float | None:
    """Estimated USD cost of the tokens used, or None while prices are unknown.
    Prices come from PRICE_IN_PER_M / PRICE_OUT_PER_M in .env, so nothing here is invented."""
    if settings.price_in_per_m is None or settings.price_out_per_m is None:
        return None
    return round((tokens_in * settings.price_in_per_m + tokens_out * settings.price_out_per_m) / 1_000_000, 6)


class Tracer:
    """Collects timings and LLM usage for one request; finish() returns a Trace and records it."""

    def __init__(self, request_id: str | None = None) -> None:
        self.request_id = request_id or uuid.uuid4().hex[:12]
        self._start = time.perf_counter()
        self.stage_ms: dict[str, float] = {}
        self.llm_calls = self.tokens_in = self.tokens_out = 0
        self.model = "none"

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Time a block of work under a stage name, adding up repeats.
        Usage: with tracer.stage("search"): results = search_policies(q)."""
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            self.stage_ms[name] = round(self.stage_ms.get(name, 0.0) + elapsed, 2)

    def add_llm(self, tokens_in: int, tokens_out: int, model: str) -> None:
        """Count one LLM call and its tokens.
        Called right after llm_client.complete_json(), e.g. tracer.add_llm(r.tokens_in, r.tokens_out, r.model)."""
        self.llm_calls += 1
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.model = model

    def finish(self, status: str) -> Trace:
        """Build the Trace, log it as one JSON line and add it to the metrics window.
        Called once per request with the final status (answered, abstained or handoff)."""
        trace = Trace(
            request_id=self.request_id,
            total_ms=round((time.perf_counter() - self._start) * 1000, 2),
            stage_ms=self.stage_ms,
            llm_calls=self.llm_calls,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            est_cost_usd=estimate_cost(self.tokens_in, self.tokens_out),
            model=self.model,
        )
        log.info(json.dumps({"status": status, **trace.model_dump()}))
        METRICS.record(trace, status)
        return trace


def _percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for an empty list. O(n log n) for the sort.
    e.g. _percentile([10, 20, 30, 40], 0.5) == 20."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct * len(ordered)) - 1)]


class Metrics:
    """Rolling window of the last 1,000 traces; enough for a demo, lost on restart (see DESIGN.md §8)."""

    def __init__(self, window: int = 1000) -> None:
        self.traces: deque[tuple[Trace, str]] = deque(maxlen=window)
        self.counters: Counter[str] = Counter()  # e.g. "llm_error:timeout", "claim_stripped:off_topic", "cache_hit:policy"
        self._lock = threading.Lock()  # requests run on worker threads while /metrics reads on the event loop

    def incr(self, name: str, amount: int = 1) -> None:
        """Count a named event since start; shown under "counters" in /metrics.
        e.g. METRICS.incr("llm_retry") after a provider timeout."""
        with self._lock:
            self.counters[name] += amount

    def record(self, trace: Trace, status: str) -> None:
        """Add one finished request to the rolling window (the oldest drops off at 1,000).
        Called by Tracer.finish(), possibly from several worker threads at once."""
        with self._lock:
            self.traces.append((trace, status))

    def summary(self) -> dict:
        """Aggregate latency (p50/p95 overall and per stage), status counts, tokens, cost and memory.
        Served at /metrics; e.g. {"requests": 12, "latency_ms": {"p50": 40.1, "p95": 61.0}, ...}."""
        with self._lock:  # copy first so a request finishing mid-summary can't change the window
            window, counters = list(self.traces), dict(self.counters)
        traces = [t for t, _ in window]
        stages: dict[str, list[float]] = {}
        for t in traces:
            for name, ms in t.stage_ms.items():
                stages.setdefault(name, []).append(ms)
        costs = [t.est_cost_usd for t in traces if t.est_cost_usd is not None]
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak_mb = peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024  # bytes on macOS, KB on Linux
        return {
            "requests": len(traces),
            "by_status": dict(Counter(s for _, s in window)),
            "latency_ms": {"p50": _percentile([t.total_ms for t in traces], 0.5),
                           "p95": _percentile([t.total_ms for t in traces], 0.95)},
            "stage_p95_ms": {name: _percentile(v, 0.95) for name, v in stages.items()},
            "llm_calls": sum(t.llm_calls for t in traces),
            "tokens_in": sum(t.tokens_in for t in traces),
            "tokens_out": sum(t.tokens_out for t in traces),
            "est_cost_usd": round(sum(costs), 6) if costs else None,
            "peak_memory_mb": round(peak_mb, 1),
            "db_size_mb": round(settings.db_path.stat().st_size / 1e6, 2) if settings.db_path.exists() else None,
            "counters": counters,
        }


METRICS = Metrics()
