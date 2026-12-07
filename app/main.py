# Read-only FastAPI endpoints for the concierge, token analytics and service metrics.
from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from datetime import date, timedelta
from sqlite3 import Connection
from typing import Annotated, TypeVar, cast
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError, StarletteHTTPException
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator

from app.agent.concierge import answer
from app.agent.llm_client import call_count
from app.config import settings
from app.db import connect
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
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import fraud_alerts
from app.tokens.metrics import compute_kpis
from app.tokens.segments import segments
from app.tokens.summary import summary

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
app = FastAPI(title="GRI Resort Intelligence")

_Result = TypeVar("_Result")
_analytics_cache: dict[tuple[str, date, date | None, int | None], object] = {}
_cache_capacity = 128


async def get_conn() -> AsyncIterator[Connection]:
    """Yield a read-only connection for one request and close it at teardown.
    Async dependencies and handlers keep SQLite on the thread that opened it."""
    with closing(connect(readonly=True)) as conn:
        yield conn


_DB = Annotated[Connection, Depends(get_conn)]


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
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled API error for request %s", request.state.request_id)
        response = _error(request, 500, "internal", "An internal error occurred.")
    response.headers["X-Request-ID"] = request.state.request_id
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
    codes: dict[int, ErrorCode] = {401: "unauthorised", 404: "not_found"}
    code = codes.get(exc.status_code, "invalid_input")
    return _error(request, exc.status_code, code, str(exc.detail), headers=exc.headers)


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


def _cached(
    route: str, load: Callable[[], _Result], *, day: date | None = None, limit: int | None = None
) -> _Result:
    """Reuse computed analytics for a snapshot and query filters.
    Restart the API after regenerating the ledger to refresh cached results."""
    key = (route, settings.as_of, day, limit)
    if key not in _analytics_cache:
        result = load()
        if len(_analytics_cache) >= _cache_capacity:
            _analytics_cache.pop(next(iter(_analytics_cache)))
        _analytics_cache[key] = result
    return cast(_Result, _analytics_cache[key])


def _answer_in_worker(question: str, member_id: str) -> AskResponse | None:
    """Run the concierge on a worker thread with its own read-only connection; None if the member is unknown.
    SQLite and the LLM call block, so this keeps the event loop free: one slow answer never stalls other users."""
    with closing(connect(settings.db_path, readonly=True)) as conn:  # SQLite connections stay on one thread
        if conn.execute("SELECT 1 FROM members WHERE member_id = ?", (member_id,)).fetchone() is None:
            return None
        return answer(conn, question, member_id)


@app.post("/concierge/ask")
async def ask(
    request: Request, body: AskRequest, member_id: Annotated[str, Depends(_demo_member)]
) -> AskResponse:
    """Answer a question for the member identified by the demo header.
    The work runs in FastAPI's threadpool (40 threads by default); a 404 means the member doesn't exist."""
    reply = await run_in_threadpool(_answer_in_worker, body.question, member_id)
    if reply is None:
        raise HTTPException(404, "Demo member was not found.")
    request.state.request_id = reply.trace.request_id
    return reply


@app.get("/tokens/kpis")
async def token_kpis(conn: _DB) -> TokenKPIs:
    """Return headline token KPIs at the configured snapshot date.
    Reuse the same values across dashboard visits."""
    return _cached("kpis", lambda: compute_kpis(conn, settings.as_of))


@app.get("/tokens/forecast")
async def token_forecast(conn: _DB) -> RedemptionForecast:
    """Return historical redemptions and the three-month projection.
    Include the forecasting method and its backtest error."""
    return _cached("forecast", lambda: forecast_redemptions(conn, settings.as_of))


@app.get("/tokens/alerts")
async def token_alerts(
    conn: _DB,
    day: Annotated[date, BeforeValidator(_iso_day), Query(alias="date")] = settings.as_of - timedelta(days=1),
    limit: Annotated[int, Query(ge=1, le=50)] = settings.analyst_capacity,
) -> list[FraudAlert]:
    """Return ranked analyst alerts for a calendar day.
    Default to the last ledger day and use the configured analyst capacity."""
    return _cached("alerts", lambda: fraud_alerts(conn, day, limit), day=day, limit=limit)


@app.get("/tokens/segments")
async def token_segments(conn: _DB) -> list[Segment]:
    """Return the member segments at the configured snapshot date.
    Each segment includes a suggested action for the token team."""
    return _cached("segments", lambda: segments(conn, settings.as_of))


@app.get("/tokens/summary")
async def token_summary(conn: _DB) -> Summary:
    """Return a summary built from the token analytics snapshot.
    Supply the underlying computed numbers alongside the text."""
    return _cached("summary", lambda: summary(conn, settings.as_of))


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
