"""Measure the concierge and analytics on synthetic data, with optional simulated HTTP load.
Write one machine-readable report and gate only the bounded performance budgets."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import resource
import socket
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from statistics import mean
from typing import Any
from unittest.mock import patch

import httpx
import yaml

from app.agent import concierge, llm_client
from app.config import settings
from app.data.generate import generate
from app.db import connect, init_db
from app.retrieval.ingest import ingest
from app.tokens.anomaly import anomalies, anomaly_eval
from app.tokens.breakage import cohort_breakage
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import alerts_by_day
from app.tokens.health import token_health
from app.tokens.metrics import compute_kpis
from app.tokens.segments import segments
from app.tokens.summary import summary

HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "concierge_cases.json").read_text())["cases"]
BUDGETS = yaml.safe_load((HERE / "perf_budgets.yaml").read_text())
ROUTES = ["/tokens/kpis", "/tokens/forecast", "/tokens/alerts", "/tokens/segments",
          "/tokens/summary", "/tokens/breakage", "/tokens/anomalies",
          "/tokens/anomalies/eval", "/tokens/health"]
BASE_URL = "http://127.0.0.1:8004"


def make_database(path: Path) -> None:
    """Build and index the same seed-42 synthetic database as the evaluation gate.
    Use a temporary path so a benchmark never changes the demo database."""
    generate(path, seed=42)
    conn = connect(path)
    try:
        init_db(conn)
        ingest(conn, settings.docs_dir)
    finally:
        conn.close()


def percentile(values: list[float], fraction: float) -> float | None:
    """Return the nearest-rank percentile, or None when there are no samples.
    Nearest rank exposes the slowest observations in small benchmark samples."""
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def trace_summary(traces: list[Any]) -> dict[str, Any]:
    """Summarise per-request timings, stages, token usage and configured cost.
    Token estimates in mock mode measure prompt size, not provider billing."""
    stages: dict[str, list[float]] = defaultdict(list)
    for trace in traces:
        for name, duration in trace.stage_ms.items():
            stages[name].append(duration)
    result = {"count": len(traces), "p50_ms": percentile([t.total_ms for t in traces], .5),
              "p95_ms": percentile([t.total_ms for t in traces], .95),
              "stage_p95_ms": {k: percentile(v, .95) for k, v in stages.items()},
              "llm_calls_per_request": mean(t.llm_calls for t in traces) if traces else None}
    for field in ("tokens_in", "tokens_out"):
        values = [getattr(t, field) for t in traces]
        result[field] = {"mean": mean(values) if values else None, "max": max(values) if values else None}
    if traces and settings.price_in_per_m is not None and settings.price_out_per_m is not None:
        cost = (result["tokens_in"]["mean"] * settings.price_in_per_m +
                result["tokens_out"]["mean"] * settings.price_out_per_m) / 1_000_000
        result.update(cost_per_question_usd=cost, cost_per_1000_usd=cost * 1000)
    else:
        result.update(cost_per_question_usd=None, cost_per_1000_usd=None)
    return result


def run_concierge(path: Path, repeats: int) -> dict[str, Any]:
    """Measure all frozen cases, including paired uncached and actual cache-hit policy runs.
    Record each individual LLM call so the prompt gate does not confuse calls with requests."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    groups: dict[str, list[Any]] = {name: [] for name in
                                  ("lookup", "policy_uncached", "policy_cached", "refusal_handoff", "other")}
    calls: list[int] = []
    cache = getattr(concierge, "_policy_cache", None)
    original = llm_client.complete_json

    def record_call(*args: Any, **kwargs: Any) -> Any:
        """Record the input tokens on each successful mock call.
        Delegate to the normal wrapper so validation and trace accounting stay intact."""
        result = original(*args, **kwargs)
        calls.append(result.tokens_in)
        return result

    conn = connect(path, readonly=True)
    try:
        mock_settings = replace(llm_client.settings, mock_llm=True, mock_llm_latency_ms=0)
        with patch.object(llm_client, "settings", mock_settings), patch.object(llm_client, "complete_json", record_call):
            for case in CASES:
                for _ in range(repeats):
                    if cache is not None:
                        cache.clear()
                    reply = concierge.answer(conn, case["question"], case["member_id"])
                    if reply.status != "answered":
                        group = "refusal_handoff"
                    elif reply.intent in ("balance", "availability"):
                        group = "lookup"
                    elif reply.intent == "policy":
                        group = "policy_uncached"
                    else:
                        group = "other"
                    groups[group].append(reply.trace)
                    if group == "policy_uncached" and cache is not None:
                        hits = concierge.METRICS.summary()["counters"].get("cache_hit:policy", 0)
                        cached = concierge.answer(conn, case["question"], case["member_id"])
                        if concierge.METRICS.summary()["counters"].get("cache_hit:policy", 0) > hits:
                            groups["policy_cached"].append(cached.trace)
    finally:
        conn.close()
    summary = {name: trace_summary(traces) for name, traces in groups.items()}
    uncached, cached = summary["policy_uncached"]["p50_ms"], summary["policy_cached"]["p50_ms"]
    return {"classes": summary, "policy_cache_present": cache is not None,
            "cache_hit_saving_p50_ms": uncached - cached if uncached is not None and cached is not None else None,
            "llm_call_count": len(calls), "max_prompt_tokens_per_call": max(calls) if calls else None,
            "mock_token_estimates": True}


def run_analytics(path: Path) -> dict[str, Any]:
    """Time each dashboard analytics function on a fresh read-only connection.
    Include a 91-day fraud queue and anomaly evaluation in the cold batch."""
    conn = connect(path, readonly=True)
    day = settings.as_of
    tasks = [("compute_kpis", lambda: compute_kpis(conn, day)),
             ("forecast_redemptions", lambda: forecast_redemptions(conn, day)),
             ("segments", lambda: segments(conn, day)), ("summary", lambda: summary(conn, day)),
             ("cohort_breakage", lambda: cohort_breakage(conn, day)),
             ("token_health", lambda: token_health(conn, day)),
             ("alerts_by_day", lambda: alerts_by_day(conn, date(2026, 9, 1), day - timedelta(days=1))),
             ("anomalies", lambda: anomalies(conn, day)), ("anomaly_eval", lambda: anomaly_eval(conn, day))]
    timings: dict[str, float] = {}
    started = time.perf_counter()
    try:
        for name, task in tasks:
            before = time.perf_counter()
            task()
            timings[name] = (time.perf_counter() - before) * 1000
    finally:
        conn.close()
    return {"functions_ms": timings, "total_ms": (time.perf_counter() - started) * 1000}


def resources(path: Path) -> dict[str, Any]:
    """Capture process peak RSS, CPU time, database size and synthetic row counts.
    Convert macOS bytes and Linux KiB to the same MiB unit."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    with closing(connect(path, readonly=True)) as conn:
        ledger = conn.execute("SELECT COUNT(*) FROM token_tx").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    return {"peak_rss_mb": usage.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024),
            "cpu_s": usage.ru_utime + usage.ru_stime, "db_size_mb": path.stat().st_size / 1_000_000,
            "ledger_rows": ledger, "chunk_count": chunks}


def run_in_process(path: Path, repeats: int) -> dict[str, Any]:
    """Run the mock concierge and cold analytics measurements against one database.
    Collect resource usage afterward so it includes both workloads."""
    return {"concierge": run_concierge(path, repeats), "analytics": run_analytics(path),
            "resources": resources(path)}


async def request_sample(client: httpx.AsyncClient, method: str, route: str,
                         body: dict[str, str] | None = None, member: str = "M-0001") -> dict[str, Any]:
    """Time one HTTP request and capture failures without aborting the workload.
    All requests use a bounded client timeout and the demo member header."""
    started = time.perf_counter()
    try:
        response = await client.request(method, route, json=body, headers={"X-Demo-Member": member})
        return {"ms": (time.perf_counter() - started) * 1000, "error": response.status_code != 200,
                "status_code": response.status_code, "body": response.json()}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ms": (time.perf_counter() - started) * 1000, "error": True, "error_detail": str(exc), "body": {}}


async def http_workload(latency_ms: int) -> dict[str, Any]:
    """Measure cold and warm dashboard loads, then 104 mixed requests at concurrency eight.
    Read server metrics after the load; every latency uses a simulated mock provider."""
    errors = 0
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(30.0), trust_env=False) as client:
        dashboard = {}
        for label in ("cold", "warm"):
            started = time.perf_counter()
            rows = [await request_sample(client, "GET", route) for route in ROUTES]
            dashboard[label] = {"total_ms": (time.perf_counter() - started) * 1000,
                                "count": len(rows), "errors": sum(row["error"] for row in rows),
                                "routes_ms": dict(zip(ROUTES, (row["ms"] for row in rows)))}
            errors += dashboard[label]["errors"]
        requests = []
        for case in CASES:
            requests.append(("POST", "/concierge/ask", {"question": case["question"]}, case["member_id"]))
        requests.append(("POST", "/concierge/ask", {"question": "Please book my resort stay for me."}, "M-0001"))
        requests.extend(("GET", route, None, "M-0001") for route in ROUTES)
        semaphore = asyncio.Semaphore(8)

        async def one(spec: tuple[str, str, dict[str, str] | None, str]) -> tuple[str, dict[str, Any]]:
            """Run one workload item under the shared concurrency limit.
            Classify answers by actual status and LLM use rather than question wording."""
            async with semaphore:
                method, route, body, member = spec
                row = await request_sample(client, method, route, body, member)
                answer = row["body"]
                if method == "GET":
                    group = "analytics"
                elif row["error"]:
                    group = "request_error"
                elif answer.get("status") != "answered":
                    group = "refusal_handoff"
                elif answer.get("intent") in ("balance", "availability"):
                    group = "lookup"
                elif answer.get("trace", {}).get("llm_calls", 0):
                    group = "llm_answer"
                else:
                    group = "policy_cached_or_other"
                return group, row

        results = await asyncio.gather(*(one(requests[i % len(requests)]) for i in range(104)))
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for group, row in results:
            groups[group].append(row)
            errors += row["error"]
        metrics_row = await request_sample(client, "GET", "/metrics")
        errors += metrics_row["error"]
        metrics = metrics_row["body"]
    counters = metrics.get("counters", {})
    rates = {}
    for name in ("analytics", "policy"):
        hits, misses = counters.get(f"cache_hit:{name}", 0), counters.get(f"cache_miss:{name}", 0)
        rates[name] = {"hits": hits, "misses": misses, "hit_rate": hits / (hits + misses) if hits + misses else None}
    classes = {}
    for name, rows in groups.items():
        values = [row["ms"] for row in rows]
        classes[name] = {"count": len(rows), "p50_ms": percentile(values, .5),
                         "p95_ms": percentile(values, .95), "max_ms": max(values),
                         "errors": sum(row["error"] for row in rows)}
    return {"simulated_provider_latency_ms": latency_ms, "concurrency": 8, "dashboard": dashboard,
            "classes": classes, "errors": errors, "cache_rates": rates,
            "server_metrics": {key: metrics.get(key) for key in
                               ("http", "counters", "cpu_s", "peak_memory_mb", "threads")}}


def wait_for_server(process: subprocess.Popen[Any]) -> None:
    """Wait up to 30 seconds for the benchmark's server to report a usable database.
    Fail promptly if the child exits so a stale listener cannot masquerade as our server."""
    deadline = time.monotonic() + 30
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"benchmark server exited with status {process.returncode}")
            try:
                response = client.get(BASE_URL + "/health")
                if response.status_code == 200 and response.json().get("db_exists"):
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(.1)
    raise TimeoutError("benchmark server did not become healthy within 30 seconds")


def run_http(path: Path, latency_ms: int) -> dict[str, Any]:
    """Launch the isolated mock API on port 8004 and always stop it afterward.
    Refuse an occupied port so another service cannot be mistaken for the benchmark."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", 8004))
        except OSError as exc:
            raise RuntimeError("port 8004 is already in use") from exc
    env = dict(os.environ, DB_PATH=str(path.resolve()), MOCK_LLM="true",
               MOCK_LLM_LATENCY_MS=str(latency_ms), WARM_CACHE="false")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                                "--port", "8004", "--log-level", "warning"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for_server(process)
        return asyncio.run(http_workload(latency_ms))
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def budget_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate inclusive gate limits and report-only HTTP targets in one compact list.
    Missing gate samples fail, while unavailable HTTP measurements remain report-only."""
    gate, target = BUDGETS["gate"], BUDGETS["targets"]
    data = report["in_process"]
    concierge_data = data["concierge"]
    classes = concierge_data["classes"]
    rows = []

    def add(metric: str, value: float | None, limit: float | None, kind: str, count: int | None = None) -> None:
        """Append one measured value, threshold and decision for the report table.
        Only gate rows can fail the process exit status."""
        status = ("PASS" if value is not None and value <= limit else "FAIL") if kind == "gate" else "REPORT"
        rows.append({"metric": metric, "value": value, "budget": limit, "status": status, "samples": count})

    add("prompt tokens/call", concierge_data["max_prompt_tokens_per_call"], gate["max_prompt_tokens_per_call"],
        "gate", concierge_data["llm_call_count"])
    for name in ("lookup", "policy_uncached", "refusal_handoff"):
        add(f"in-process {name} p95 ms", classes[name]["p95_ms"], gate["in_process_p95_ms"], "gate", classes[name]["count"])
    add("cold analytics batch ms", data["analytics"]["total_ms"], gate["cold_analytics_ms"], "gate", 1)
    if "http" in report:
        http = report["http"]
        label = f"(simulated provider latency {http['simulated_provider_latency_ms']} ms)"
        add(f"HTTP errors {label}", http["errors"], gate["http_errors"], "gate", 104 + 2 * len(ROUTES) + 1)
        for name, key in (("lookup", "http_lookup_p95_ms"), ("llm_answer", "http_llm_answer_p95_ms")):
            group = http["classes"].get(name, {})
            add(f"HTTP {name} p95 ms {label}", group.get("p95_ms"), target[key], "target", group.get("count", 0))
        add(f"HTTP warm dashboard ms {label}", http["dashboard"]["warm"]["total_ms"], target["warm_dashboard_ms"], "target", len(ROUTES))
        add(f"HTTP cold dashboard ms {label}", http["dashboard"]["cold"]["total_ms"], None, "target", len(ROUTES))
    return rows


def print_report(report: dict[str, Any]) -> None:
    """Print budget decisions with sample sizes and a clear simulated-latency label.
    Detailed stages, tokens, resources and cache rates remain in the JSON report."""
    print("metric | value | budget | result | samples")
    for row in report["budgets"]:
        value = f"{row['value']:.2f}" if row["value"] is not None else "unavailable"
        budget = f"<= {row['budget']}" if row["budget"] is not None else "report only"
        print(f"{row['metric']} | {value} | {budget} | {row['status']} | {row['samples']}")
    if settings.price_in_per_m is None or settings.price_out_per_m is None:
        print("Cost: price not configured; mock token estimates are in the JSON report.")
    else:
        print("Cost per question and per 1,000 questions: see the JSON report (configured prices).")
    if not report["in_process"]["concierge"]["policy_cache_present"]:
        print("Policy-answer cache not found; cached comparison unavailable.")


def main() -> int:
    """Run the benchmark CLI and write a JSON report at the requested output path.
    Return a nonzero exit status only when an enforced gate fails."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="existing indexed synthetic database (default: fresh seed 42)")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--llm-latency-ms", type=int, default=300)
    parser.add_argument("--out", type=Path, default=HERE / "perf_report.json")
    args = parser.parse_args()
    if args.repeats < 1 or args.llm_latency_ms < 0:
        parser.error("repeats must be positive and latency must be nonnegative")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="gri-perf-") as temp:
        path = args.db.resolve() if args.db else Path(temp) / "gri.db"
        if args.db and not path.is_file():
            parser.error(f"database does not exist: {path}")
        if not args.db:
            make_database(path)
        report = {"in_process": run_in_process(path, args.repeats)}
        if args.http:
            report["http"] = run_http(path, args.llm_latency_ms)
        report["budgets"] = budget_rows(report)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print_report(report)
        return int(any(row["status"] == "FAIL" for row in report["budgets"]))


if __name__ == "__main__":
    raise SystemExit(main())
