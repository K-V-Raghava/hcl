"""Benchmark the concierge over HTTP and time analytics separately.
Save fixed sweeps or SLO ramps in the operations dashboard's report format."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import resource
import statistics
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter, process_time
from typing import Literal

import httpx
import yaml

from app.schemas import AskResponse, Status

LOG = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
RAMP_NOTES = (
    "The same questions recur within and across levels. Verified policy answers may hit a per-worker cache. "
    "Use llm_calls to distinguish warm and uncached requests."
)
SLO_NAMES = {"error_rate_max", "code_p95_ms_max", "latency_p95_ms_max", "latency_p99_ms_max"}
ANALYTICS = ("/tokens/kpis", "/tokens/alerts")


@dataclass(frozen=True)
class Question:
    """One synthetic prompt with the signed-in member and optional expected decision."""

    id: str
    question: str
    member: str
    category: str
    expected_status: Status | None


@dataclass(frozen=True)
class RequestRecord:
    """One attempted request, including HTTP failures with no application trace."""

    id: str
    latency_ms: float
    http_status: int | None = None
    timeout: bool = False
    error: str | None = None
    status: Status | None = None
    reason: str | None = None
    intent: str | None = None
    total_ms: float | None = None
    llm_ms: float | None = None
    code_ms: float | None = None
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    expected_status_match: bool | None = None
    model: str | None = None
    stage_ms: dict[str, float] | None = None


def percentiles(values: list[float]) -> dict[str, float | None]:
    """Return nearest-rank p50, p95 and p99 from one sort.
    Empty samples have null percentiles, so missing traces cannot pass a latency target."""
    ordered = sorted(values)
    return {f"p{rank}": ordered[math.ceil(rank * len(ordered) / 100) - 1] if ordered else None
            for rank in (50, 95, 99)}


def summarize(records: list[RequestRecord], concurrency: int, wall_s: float) -> dict:
    """Aggregate one level, using all attempted latencies and successful responses for RPS.
    Failed requests with a known expected decision count as mismatches."""
    latencies = [record.latency_ms for record in records]
    matches = [record.expected_status_match for record in records if record.expected_status_match is not None]
    ok = sum(record.status is not None and record.error is None for record in records)
    return {
        "concurrency": concurrency,
        "requests": len(records),
        "ok": ok,
        "errors": len(records) - ok,
        "http_429": sum(record.http_status == 429 for record in records),
        "timeouts": sum(record.timeout for record in records),
        "wall_s": wall_s,
        "rps": ok / wall_s if wall_s > 0 else 0.0,
        "latency_ms": {**percentiles(latencies), "mean": statistics.fmean(latencies) if latencies else None,
                       "max": max(latencies, default=None)},
        "code_ms": percentiles([record.code_ms for record in records if record.code_ms is not None]),
        "llm_ms": percentiles([record.llm_ms for record in records if record.llm_ms is not None]),
        "llm_calls": sum(record.llm_calls for record in records),
        "tokens_in": sum(record.tokens_in for record in records),
        "tokens_out": sum(record.tokens_out for record in records),
        "status_counts": dict(Counter(record.status for record in records if record.status is not None)),
        "expected_status_match": statistics.fmean(matches) if matches else None,
    }


def evaluate_slo(level: dict, targets: dict[str, float]) -> dict:
    """Compare a level's measurements to inclusive target limits.
    Keep target, measurement and verdict in the dashboard report."""
    actual = {
        "error_rate_max": level["errors"] / level["requests"] if level["requests"] else None,
        "code_p95_ms_max": level["code_ms"]["p95"],
        "latency_p95_ms_max": level["latency_ms"]["p95"],
        "latency_p99_ms_max": level["latency_ms"]["p99"],
    }
    result = {name: {"target": target, "actual": actual[name],
                     "pass": actual[name] is not None and actual[name] <= target}
              for name, target in targets.items()}
    return {"slo": result, "pass": all(check["pass"] for check in result.values())}


def stop_ramp(levels: list[dict]) -> bool:
    """Stop the ramp after two consecutive levels breach one or more targets.
    A passing level resets the breach streak."""
    return len(levels) >= 2 and all(not level["pass"] for level in levels[-2:])


def ramp_summary(levels: list[dict], targets: dict[str, float]) -> dict:
    """Report the passing capacity, first breaches and the first sub-10% throughput gain.
    A target never reached during the ramp has no breach entry."""
    passing = [level for level in levels if level["pass"]]
    breaches = {}
    for level in levels:
        for name, check in level["slo"].items():
            if name not in breaches and not check["pass"]:
                breaches[name] = {"concurrency": level["concurrency"], "slo": name, "actual": check["actual"]}
    knee = next((level["concurrency"] for prev, level in zip(levels, levels[1:])
                 if prev["rps"] > 0 and 10 * level["rps"] < 11 * prev["rps"]), None)
    return {
        "slo_targets": targets,
        "max_concurrency_within_slo": max((level["concurrency"] for level in passing), default=None),
        "max_rps_within_slo": max((level["rps"] for level in passing), default=None),
        "first_breach": next(iter(breaches.values()), None),
        "first_breach_by_slo": breaches,
        "knee_concurrency": knee,
    }


async def _ask(
    client: httpx.AsyncClient, semaphore: asyncio.Semaphore, question: Question,
) -> RequestRecord:
    """Send one signed-in concierge request and retain only timing and decision metadata.
    Start the HTTP timer after acquiring the load generator's semaphore."""
    async with semaphore:
        started = perf_counter()
        status = None
        timeout = False
        try:
            response = await client.post("/concierge/ask", headers={"X-Demo-Member": question.member},
                                         json={"question": question.question})
            status = response.status_code
            response.raise_for_status()
            answer = AskResponse.model_validate_json(response.content)
        except httpx.TimeoutException as exc:
            timeout = True
            error = type(exc).__name__
        except (httpx.HTTPError, ValueError) as exc:
            error = type(exc).__name__
        else:
            trace = answer.trace
            llm_ms = trace.stage_ms.get("llm", 0.0)
            return RequestRecord(
                id=question.id, latency_ms=(perf_counter() - started) * 1000,
                http_status=status, status=answer.status, reason=answer.reason, intent=answer.intent,
                total_ms=trace.total_ms,
                llm_ms=llm_ms, code_ms=round(trace.total_ms - llm_ms, 2),
                llm_calls=trace.llm_calls, tokens_in=trace.tokens_in, tokens_out=trace.tokens_out,
                expected_status_match=(answer.status == question.expected_status
                                       if question.expected_status is not None else None),
                model=trace.model, stage_ms=trace.stage_ms,
            )
        return RequestRecord(
            id=question.id, latency_ms=(perf_counter() - started) * 1000, http_status=status, timeout=timeout,
            error=error, expected_status_match=False if question.expected_status is not None else None,
        )


async def _analytics(client: httpx.AsyncClient) -> dict[str, dict]:
    """Measure one request to each analytics route, outside the concierge wall clock.
    Report failures alongside timings so a timeout cannot look like a successful measurement."""
    results = {}
    for path in ANALYTICS:
        started = perf_counter()
        try:
            response = await client.get(path)
        except httpx.RequestError as exc:
            results[path] = {"latency_ms": (perf_counter() - started) * 1000, "http_status": None,
                             "error": type(exc).__name__}
        else:
            results[path] = {"latency_ms": (perf_counter() - started) * 1000, "http_status": response.status_code}
    return results


async def _server_metrics(client: httpx.AsyncClient) -> dict:
    """Read optional process telemetry before or after the timed concierge load.
    In multi-worker servers, snapshots may describe different workers."""
    try:
        response = await client.get("/metrics")
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    metrics = {key: payload[key] for key in ("cpu_s", "threads", "peak_memory_mb", "uptime_s") if key in payload}
    counters = payload.get("counters")
    if isinstance(counters, dict):
        metrics["policy_cache_hits"] = counters.get("cache_hit:policy", 0)
        metrics["policy_cache_misses"] = counters.get("cache_miss:policy", 0)
    return metrics


async def run_load(
    base_url: str, questions: list[Question], levels: list[int], timeout: float,
    targets: dict[str, float] | None,
) -> list[dict]:
    """Run levels sequentially and requests within each level concurrently.
    Cycle prompts to give each ramp level at least five requests per slot."""
    results = []
    for concurrency in levels:
        limit = max(len(questions), 5 * concurrency) if targets is not None else len(questions)
        limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False, limits=limits) as client:
            before = await _server_metrics(client)
            semaphore = asyncio.Semaphore(concurrency)
            cpu_started = process_time()
            started = perf_counter()
            records = await asyncio.gather(*(_ask(client, semaphore, questions[i % len(questions)])
                                             for i in range(limit)))
            wall_s = perf_counter() - started
            level = summarize(records, concurrency, wall_s)
            level["client_cpu_s"] = process_time() - cpu_started
            level["server_metrics"] = {"before": before, "after": await _server_metrics(client)}
            level["analytics_ms"] = await _analytics(client)
        level["records"] = [asdict(record) for record in records]
        if targets is not None:
            level.update(evaluate_slo(level, targets))
        results.append(level)
        LOG.info("Concurrency %d: %d/%d successful, %.1f requests/s, %d LLM calls%s", concurrency,
                 level["ok"], limit, level["rps"], level["llm_calls"],
                 f", SLO {'pass' if level['pass'] else 'breach'}" if targets is not None else "")
        if targets is not None and stop_ramp(results):
            break
    return results


def write_report(path: Path, run: dict) -> None:
    """Replace the same-labelled run while retaining other runs and refreshing generated_at.
    Write atomically so the UI can read the report while a new run is published."""
    try:
        runs = json.loads(path.read_text(encoding="utf-8"))["runs"]
    except FileNotFoundError:
        runs = []
    report = {"generated_at": datetime.now(timezone.utc).isoformat(),
              "runs": [entry for entry in runs if entry["label"] != run["label"]] + [run]}
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    Path(file.name).replace(path)


def _load_targets(path: Path, profile: str) -> dict[str, float]:
    """Read the requested SLO profile and reject unknown or invalid metric limits.
    A missing profile is a CLI error, preventing an unintentional untargeted sweep."""
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    targets = config.get(profile) if isinstance(config, dict) else None
    if not isinstance(targets, dict) or not targets or targets.keys() - SLO_NAMES:
        raise ValueError(f"Missing or invalid SLO profile {profile!r} in {path}")
    for name, value in targets.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid SLO limit for {name}: {value}")
        if name == "error_rate_max" and value > 1:
            raise ValueError("error_rate_max must be a fraction between zero and one")
    return targets


def _raise_open_file_limit(concurrency: int) -> None:
    """Allow enough sockets for the largest requested level on low-limit systems.
    Leave existing higher limits unchanged and log failures to raise them."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    desired = 4 * concurrency + 64
    if soft == resource.RLIM_INFINITY or soft >= desired:
        return
    ceiling = desired if hard == resource.RLIM_INFINITY else min(hard, desired)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (ceiling, hard))
    except (OSError, ValueError) as exc:
        LOG.warning("Could not raise open-file limit from %d to %d: %s", soft, ceiling, exc)
    else:
        LOG.info("Open-file limit raised from %d to %d", soft, ceiling)
        if ceiling < desired:
            LOG.warning("Open-file hard limit %d is below the requested %d", ceiling, desired)


def _log_table(levels: list[dict]) -> None:
    """Log a Markdown comparison of throughput, percentiles and failures.
    Use a dash where the server returned no application traces."""
    lines = [
        "| Concurrency | Requests | RPS | p50 ms | p95 ms | p99 ms | Code p95 ms | Errors | 429 | Timeouts | SLO |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
    ]
    for level in levels:
        measurements = [level["latency_ms"][f"p{rank}"] for rank in (50, 95, 99)] + [level["code_ms"]["p95"]]
        pcts = " | ".join(f"{value:.2f}" if value is not None else "—" for value in measurements)
        slo = ("pass" if level["pass"] else "breach") if "pass" in level else "—"
        lines.append(f"| {level['concurrency']} | {level['requests']} | {level['rps']:.2f} | {pcts} | "
                     f"{level['errors']} | {level['http_429']} | {level['timeouts']} | {slo} |")
    LOG.info("\n%s", "\n".join(lines))


def _model_name(mode: Literal["mock", "live"], levels: list[dict]) -> str:
    """Derive the responding model from traces without accessing provider configuration.
    Report an unknown live model if every request avoided inference or failed."""
    return "mock" if mode == "mock" else next((
        record["model"] for level in levels for record in level["records"]
        if record["llm_calls"] and record["model"] not in {None, "", "none", "mock", "unknown"}
    ), "unknown")


def main() -> None:
    """Parse CLI arguments, run the sweep or ramp, and publish the UI report.
    Run mock and live modes against an already configured server."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    levels_group = parser.add_mutually_exclusive_group(required=True)
    levels_group.add_argument("--concurrency", help="Comma-separated fixed sweep")
    levels_group.add_argument("--ramp", help="Increasing comma-separated SLO ramp")
    parser.add_argument("--slo", type=Path, default=HERE / "load_slo.yaml")
    parser.add_argument("--slo-profile", choices=("mock", "live"))
    parser.add_argument("--label", required=True)
    parser.add_argument("--mode", required=True, choices=("mock", "live"))
    parser.add_argument("--db", required=True, help="Database label for the report")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        levels = [int(value) for value in (args.ramp or args.concurrency).split(",")]
        if any(level <= 0 for level in levels) or (args.ramp and sorted(set(levels)) != levels):
            raise ValueError("Levels must be positive, and a ramp must increase at each step")
        if not math.isfinite(args.timeout) or args.timeout <= 0 or (args.limit is not None and args.limit < 1):
            raise ValueError("Timeout and limit must be positive")
        questions = [Question(**row) for row in json.loads((HERE / "load_questions.json").read_text(encoding="utf-8"))]
        questions = questions[:args.limit]
        if not questions:
            raise ValueError("The load question set is empty")
        targets = _load_targets(args.slo, args.slo_profile or args.mode) if args.ramp else None
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        parser.error(str(exc))

    _raise_open_file_limit(max(levels))
    results = asyncio.run(run_load(args.base_url, questions, levels, args.timeout, targets))
    run = {
        "label": args.label, "mode": args.mode, "model": _model_name(args.mode, results),
        "db": args.db, "questions": len(questions), "levels": results,
        "notes": [
            RAMP_NOTES,
            "Analytics and telemetry run outside the concierge timing window.",
            "Client latency starts at semaphore admission. All failed HTTP requests count toward error rate.",
        ],
    }
    if targets is not None:
        run.update(ramp_summary(results, targets))
    write_report(args.out, run)
    _log_table(results)


if __name__ == "__main__":
    main()
