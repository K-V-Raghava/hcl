# Read-only FastAPI endpoints for the concierge, token analytics and service metrics.
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, asynccontextmanager, closing, suppress
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import Annotated, TypeVar, cast
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError, StarletteHTTPException
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles

from app.agent.concierge import answer
from app.agent.llm_client import call_count
from app.config import _flag, settings
from app.db import connect
from app.forecast.api import router as forecast_router
from app.observability import METRICS
from app.schemas import (
    AskRequest,
    AskResponse,
    ErrorBody,
    ErrorCode,
    ErrorResponse,
    FraudAlert,
    RedemptionForecast,
    Segment,
    Summary,
    TokenKPIs,
)
from app.tokens.anomaly import AnomalyAlert, anomalies, anomaly_eval
from app.tokens.breakage import BreakageReport, cohort_breakage
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import fraud_alerts
from app.tokens.health import HealthReport, token_health
from app.tokens.incentives import IncentivePlan, incentives
from app.tokens.metrics import compute_kpis
from app.tokens.segments import segments
from app.tokens.summary import summary

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
_Result = TypeVar("_Result")
_ConnectionFactory = Callable[[], AbstractContextManager[Connection]]
_analytics_cache: dict[tuple[str, date, date | None, int | None], object] = {}
_analytics_lock = Lock()
_cache_capacity = 128


async def get_conn() -> _ConnectionFactory:
    """Provide a factory for a read-only analytics connection.
    The worker enters and closes the context on its own thread."""
    path = settings.db_path
    return lambda: closing(connect(path, readonly=True))


_DB = Annotated[_ConnectionFactory, Depends(get_conn)]


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Schedule cache warming when enabled and yield immediately to serve requests.
    Cancel any remaining warming on shutdown."""
    if not _flag("WARM_CACHE", True):
        yield
        return
    warmup = asyncio.create_task(_warm_analytics(await get_conn()))
    try:
        yield
    finally:
        warmup.cancel()
        with suppress(asyncio.CancelledError):
            await warmup


app = FastAPI(title="GRI Resort Intelligence", lifespan=_lifespan)
app.include_router(forecast_router)  # D1: read-only routes over the published forecast bundle
app.add_middleware(GZipMiddleware, minimum_size=1024)
_ROOT = Path(__file__).resolve().parents[1]
LOAD_REPORT_PATH = _ROOT / "evaluation" / "results" / "load_report.json"
app.mount("/ui", StaticFiles(directory=_ROOT / "frontend" / "web", html=True), name="web_ui")


@app.get("/perf/load-report")
def load_report(request: Request) -> JSONResponse:
    """Serve the most recently saved load test report for the ops dashboard.
    A missing run has its own empty state, while unreadable results are logged."""
    try:
        return JSONResponse(json.loads(LOAD_REPORT_PATH.read_text(encoding="utf-8")))
    except FileNotFoundError as exc:
        raise HTTPException(404, "No load report yet.") from exc
    except (OSError, ValueError):
        logger.exception("Could not read the load report at %s", LOAD_REPORT_PATH)
        return _error(request, 500, "internal", "The load report could not be read.")


def _error(
    request: Request,
    status: int,
    code: ErrorCode,
    message: str,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a response using the shared error schema.
    Include the same request ID that the middleware sends in the header."""
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, details=details or {}),
        request_id=request.state.request_id,
    )
    return JSONResponse(status_code=status, content=body.model_dump(), headers=headers)


@app.middleware("http")
async def _request_id(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Attach a short ID to each HTTP response and log unhandled failures.
    Catch unexpected errors here so even a 500 carries the request ID header."""
    request.state.request_id = uuid4().hex[:12]
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled API error for request %s", request.state.request_id)
        response = _error(request, 500, "internal", "An internal error occurred.")
    response.headers["X-Request-ID"] = request.state.request_id
    route = request.scope.get("route")  # the template, e.g. /tokens/alerts, keeps the metric set small
    METRICS.record_http(getattr(route, "path", "unmatched"), response.status_code,
                        round((time.perf_counter() - start) * 1000, 2))
    return response


@app.exception_handler(RequestValidationError)
async def _invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return field-level details for an invalid request.
    Include the field location and validation message for each failure."""
    fields = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
    return _error(request, 400, "invalid_input", "Check the request fields.", {"fields": fields})


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Translate route and framework HTTP errors to the shared schema.
    Preserve protocol headers such as Allow for method errors."""
    codes: dict[int, ErrorCode] = {401: "unauthorised", 404: "not_found", 503: "internal"}
    code = codes.get(exc.status_code, "invalid_input")
    detail = exc.detail
    if isinstance(detail, dict):  # D1 routes nest a readable message under "error"
        detail = detail.get("error", {}).get("message", str(detail))
    return _error(request, exc.status_code, code, str(detail), headers=exc.headers)


@app.exception_handler(FileNotFoundError)
async def _database_missing(request: Request, exc: FileNotFoundError) -> JSONResponse:
    """Return a service error when the configured database is missing.
    Tell the operator how to create the database for the demo."""
    return _error(request, 503, "internal", "Database missing. Run the generator first.")


async def _demo_member(
    member_id: Annotated[str | None, Header(alias="X-Demo-Member")] = None,
) -> str:
    """Read and validate the demo member header.
    Return a 401 when the header is missing or outside the member ID format."""
    if member_id is None or not re.fullmatch(r"M-[0-9]{4}", member_id):
        raise HTTPException(401, "Provide an X-Demo-Member header such as M-0001.")
    return member_id


def _iso_day(value: object) -> object:
    """Require the ISO calendar date format for the alerts query.
    Pydantic checks the calendar date after this format check."""
    if isinstance(value, str) and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Use YYYY-MM-DD for the alert date.")
    return value


def _analytics_in_worker(
    open_conn: _ConnectionFactory, load: Callable[[Connection, date], _Result], as_of: date
) -> _Result:
    """Compute one analytics result with a read-only SQLite connection.
    The connection is opened, used and closed on the same worker thread."""
    with open_conn() as conn:
        return load(conn, as_of)


async def _cached(
    route: str, open_conn: _ConnectionFactory, load: Callable[[Connection, date], _Result],
    *, day: date | None = None, limit: int | None = None,
) -> _Result:
    """Reuse computed analytics for a snapshot and query filters.
    Run misses in the worker pool and release the cache lock during computation."""
    as_of = settings.as_of
    key = (route, as_of, day, limit)
    with _analytics_lock:
        if key in _analytics_cache:
            METRICS.incr("cache_hit:analytics")
            return cast(_Result, _analytics_cache[key])

    METRICS.incr("cache_miss:analytics")
    result = await run_in_threadpool(_analytics_in_worker, open_conn, load, as_of)
    with _analytics_lock:
        # Concurrent misses can compute twice. Keep the first result already cached.
        if key in _analytics_cache:
            return cast(_Result, _analytics_cache[key])
        if len(_analytics_cache) >= _cache_capacity:
            _analytics_cache.pop(next(iter(_analytics_cache)))
        _analytics_cache[key] = result
    return result


def _answer_in_worker(question: str, member_id: str, session_id: str | None) -> AskResponse | None:
    """Answer with the member's session context and a worker-owned read-only connection.
    Return None if the member is unknown."""
    with closing(connect(settings.db_path, readonly=True)) as conn:  # SQLite connections stay on one thread
        if conn.execute("SELECT 1 FROM members WHERE member_id = ?", (member_id,)).fetchone() is None:
            return None
        return answer(conn, question, member_id, session_id=session_id)


@app.post("/concierge/ask")
async def ask(
    request: Request, body: AskRequest, member_id: Annotated[str, Depends(_demo_member)]
) -> AskResponse:
    """Answer for the member identified by the demo header in the supplied session.
    Run the lookup and answer in a worker and raise a 404 for an unknown member."""
    reply = await run_in_threadpool(_answer_in_worker, body.question, member_id, body.session_id)
    if reply is None:
        raise HTTPException(404, "Demo member was not found.")
    request.state.request_id = reply.trace.request_id
    return reply


@app.get("/tokens/kpis")
async def token_kpis(open_conn: _DB) -> TokenKPIs:
    """Return headline token KPIs at the configured snapshot date.
    Reuse the same values across dashboard visits."""
    return await _cached("kpis", open_conn, compute_kpis)


@app.get("/tokens/forecast")
async def token_forecast(open_conn: _DB) -> RedemptionForecast:
    """Return historical redemptions and the three-month projection.
    Include the forecasting method and its backtest error."""
    return await _cached("forecast", open_conn, forecast_redemptions)


@app.get("/tokens/alerts")
async def token_alerts(
    open_conn: _DB,
    day: Annotated[date | None, BeforeValidator(_iso_day), Query(alias="date")] = None,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
) -> list[FraudAlert]:
    """Return ranked analyst alerts for a calendar day.
    Default to the last ledger day and use the configured analyst capacity."""
    alert_day = day if day is not None else settings.as_of - timedelta(days=1)
    alert_limit = limit if limit is not None else settings.analyst_capacity
    return await _cached(
        "alerts", open_conn, lambda conn, _: fraud_alerts(conn, alert_day, alert_limit),
        day=alert_day, limit=alert_limit,
    )


@app.get("/tokens/segments")
async def token_segments(open_conn: _DB) -> list[Segment]:
    """Return the member segments at the configured snapshot date.
    Each segment includes a suggested action for the token team."""
    return await _cached("segments", open_conn, segments)


@app.get("/tokens/summary")
async def token_summary(open_conn: _DB) -> Summary:
    """Return a summary built from the token analytics snapshot.
    Supply the underlying computed numbers alongside the text."""
    return await _cached("summary", open_conn, summary)


@app.get("/tokens/breakage")
async def token_breakage(open_conn: _DB) -> BreakageReport:
    """Return realised breakage and projected expiry by issuance cohort.
    Reuse the cached report for the configured snapshot date."""
    return await _cached("breakage", open_conn, cohort_breakage)


@app.get("/tokens/anomalies")
async def token_anomalies(open_conn: _DB, top_n: Annotated[int, Query(ge=1, le=100)] = 20) -> list[AnomalyAlert]:
    """Return ranked anomalies from the retrospective report.
    Cache each requested ranking size independently."""
    return await _cached("anomalies", open_conn, partial(anomalies, top_n=top_n), limit=top_n)


@app.get("/tokens/anomalies/eval")
async def token_anomaly_eval(
    open_conn: _DB, top_n: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, int | float | None]:
    """Return retrospective fixture precision and recall with their sample counts.
    Use the same ranking size as the report displayed alongside the evaluation."""
    return await _cached("anomalies/eval", open_conn, partial(anomaly_eval, top_n=top_n), limit=top_n)


@app.get("/tokens/health")
async def token_health_report(open_conn: _DB) -> HealthReport:
    """Return D3 runtimes, analyst workload and transaction-mix drift.
    Cache the report so dashboard visits reuse the same batch measurements."""
    return await _cached("health", open_conn, token_health)


@app.get("/tokens/incentives")
async def token_incentives(
    open_conn: _DB, limit: Annotated[int, Query(ge=1, le=500)] = 50,
    budget_rt: Annotated[int | None, Query(ge=0)] = None,
) -> IncentivePlan:
    """Return a budgeted campaign plan and its first requested recommendations.
    Cache the full plan by budget so changing the display limit reuses the same selection."""
    plan = await _cached("incentives", open_conn, partial(incentives, budget_rt=budget_rt), limit=budget_rt)
    return plan.model_copy(update={"offers": plan.offers[:limit]})


async def _warm_analytics(open_conn: _ConnectionFactory) -> None:
    """Warm the default dashboard queries after startup using their normal worker path.
    Log each duration and keep trying other reports if one fails."""
    for route in (
        token_kpis, token_forecast, token_alerts, token_segments, token_summary,
        token_breakage, token_health_report,
    ):
        started = time.perf_counter()
        try:
            await route(open_conn)
        except Exception:
            logger.exception("Analytics warm-up failed for %s (%.2f ms)", route.__name__,
                             (time.perf_counter() - started) * 1000)
        else:
            logger.info("Analytics warm-up %s: %.2f ms", route.__name__, (time.perf_counter() - started) * 1000)


@app.get("/metrics")
async def metrics() -> dict:
    """Return application metrics and the process-wide LLM call count.
    Latencies and usage in the summary come from recent concierge traces."""
    return {**METRICS.summary(), "llm_calls_total": call_count()}


@app.get("/health")
async def health() -> dict[str, str | bool]:
    """Return service status and check whether the configured DB exists.
    Give the UI the demo clock and mock mode for display."""
    return {
        "status": "ok",
        "db_exists": settings.db_path.is_file(),
        "mock_llm": settings.mock_llm,
        "as_of": settings.as_of.isoformat(),
    }
