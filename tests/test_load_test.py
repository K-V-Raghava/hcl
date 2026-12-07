"""Check the HTTP benchmark's statistics, ramp rules and report contract.
The fixtures run without a network service or a model provider."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from evaluation import load_test as load


def test_nearest_rank_percentiles() -> None:
    """Check an unsorted sample at the median and tails.
    Empty samples carry nulls so absent traces do not look like zero latency."""
    assert load.percentiles([100, 5, 10, 15]) == {"p50": 10, "p95": 100, "p99": 100}
    assert load.percentiles(list(range(1, 101))) == {"p50": 50, "p95": 95, "p99": 99}
    assert load.percentiles([]) == {"p50": None, "p95": None, "p99": None}


def test_level_summary_and_report(tmp_path: Path) -> None:
    """Check RPS, failures and decision accuracy against hand-computed values.
    Saving a repeated label replaces that run and keeps other labels."""
    records = [
        load.RequestRecord("L01", 10, http_status=200, status="answered", code_ms=4, llm_ms=1,
                           llm_calls=1, tokens_in=50, tokens_out=8, expected_status_match=True),
        load.RequestRecord("L02", 30, http_status=200, status="abstained", code_ms=5, llm_ms=0),
        load.RequestRecord("L03", 20, http_status=429, error="HTTPStatusError", expected_status_match=False),
        load.RequestRecord("L04", 60, timeout=True, error="ReadTimeout"),
    ]
    level = load.summarize(records, concurrency=2, wall_s=0.5)
    assert level == {
        "concurrency": 2, "requests": 4, "ok": 2, "errors": 2, "http_429": 1, "timeouts": 1,
        "wall_s": 0.5, "rps": 4, "latency_ms": {"p50": 20, "p95": 60, "p99": 60, "mean": 30, "max": 60},
        "code_ms": {"p50": 4, "p95": 5, "p99": 5}, "llm_ms": {"p50": 0, "p95": 1, "p99": 1},
        "llm_calls": 1, "tokens_in": 50, "tokens_out": 8,
        "status_counts": {"answered": 1, "abstained": 1}, "expected_status_match": 0.5,
    }
    run = {"label": "small", "mode": "mock", "model": "mock", "db": "data/gri.db", "questions": 4, "levels": [level]}
    path = tmp_path / "reports" / "load_report.json"
    load.write_report(path, run)
    large = {**run, "label": "large", "db": "data/gri_large.db"}
    load.write_report(path, large)
    replacement = {**run, "questions": 5}
    load.write_report(path, replacement)
    result = json.loads(path.read_text())
    assert result == {"generated_at": result["generated_at"], "runs": [large, replacement]}
    assert isinstance(result["generated_at"], str) and result["generated_at"].endswith("+00:00")
    assert load.summarize([], concurrency=1, wall_s=0)["expected_status_match"] is None
    assert load.summarize([], concurrency=1, wall_s=0)["rps"] == 0


def test_slo_summary_and_stop_rule() -> None:
    """Exercise inclusive SLOs, recovery, a two-level breach streak and the knee.
    Capacity is computed only from levels where every configured target passed."""
    targets = {"error_rate_max": 0, "code_p95_ms_max": 5, "latency_p95_ms_max": 100, "latency_p99_ms_max": 250}
    levels = []
    rows = [(1, 100, 0, 5, 100, 250), (2, 180, 0, 6, 100, 230), (4, 195, 0, 4, 90, 185),
            (8, 240, 1, 4, 101, 260), (16, 250, 0, None, 100, 250)]
    for concurrency, rps, errors, code_p95, p95, p99 in rows:
        level = {"concurrency": concurrency, "rps": rps, "requests": 100, "errors": errors,
                 "code_ms": {"p95": code_p95}, "latency_ms": {"p95": p95, "p99": p99}}
        levels.append({**level, **load.evaluate_slo(level, targets)})
    assert [level["pass"] for level in levels] == [True, False, True, False, False]
    assert not load.stop_ramp(levels[:2])
    assert not load.stop_ramp(levels[:4])
    assert load.stop_ramp(levels)
    assert levels[3]["slo"]["error_rate_max"] == {"target": 0, "actual": 0.01, "pass": False}

    ramp = load.ramp_summary(levels, targets)
    assert ramp["max_concurrency_within_slo"] == 4
    assert ramp["max_rps_within_slo"] == 195
    assert ramp["first_breach"] == {"concurrency": 2, "slo": "code_p95_ms_max", "actual": 6}
    assert ramp["first_breach_by_slo"]["latency_p99_ms_max"]["concurrency"] == 8
    assert ramp["knee_concurrency"] == 4
    exact_growth = [{**levels[0], "rps": 100}, {**levels[1], "rps": 110}]
    assert load.ramp_summary(exact_growth, targets)["knee_concurrency"] is None


def test_ramp_cycles_questions_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run four potential levels against fake HTTP results.
    A 429 on every request should stop the ramp after levels one and two."""
    def respond(request: httpx.Request) -> httpx.Response:
        """Serve fake benchmark traffic without any sockets.
        Reject concierge requests and accept the analytics and telemetry probes."""
        if request.url.path == "/concierge/ask":
            assert request.headers["X-Demo-Member"] == "M-0001"
            assert json.loads(request.content) == {"question": "Test question"}
            return httpx.Response(429)
        return httpx.Response(200, json={})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(load.httpx, "AsyncClient",
                        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs))
    question = load.Question("L001", "Test question", "M-0001", "policy", "answered")
    levels = asyncio.run(load.run_load("http://test", [question], [1, 2, 4, 8], 1, {"error_rate_max": 0}))
    assert [(level["concurrency"], level["requests"], level["http_429"]) for level in levels] == [(1, 5, 5), (2, 10, 10)]
    assert all(level["expected_status_match"] == 0 for level in levels)
    assert all(record["http_status"] == 429 for level in levels for record in level["records"])
