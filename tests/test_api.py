# Exercise the public API against a generated and ingested temporary database.
from __future__ import annotations

import ast
import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from sqlite3 import Connection

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import TypeAdapter

from app import main as api
from app import observability
from app.config import settings
from app.data.generate import generate
from app.db import connect
from app.retrieval.ingest import ingest
from app.schemas import (
    AskResponse, ErrorResponse, FraudAlert, RedemptionForecast, Segment, Summary, TokenKPIs,
)

_MEMBER = {"X-Demo-Member": "M-0001"}


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate and ingest one scratch database for the module.
    Share the seeded read-only snapshot across the API tests."""
    path = tmp_path_factory.mktemp("api") / "gri.db"
    generate(path)
    with closing(connect(path)) as conn:
        ingest(conn, settings.docs_dir)
    return path


@pytest.fixture
def client(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Point requests and filesystem-backed metrics at the test database.
    Reset the analytics cache so calls in one test cannot mask failures in another."""
    async def scratch_conn() -> AsyncIterator[Connection]:
        """Yield the scratch DB on the same thread as the async route.
        Close the connection after each request as the live dependency does."""
        with closing(connect(db_path, readonly=True)) as conn:
            yield conn

    test_settings = replace(settings, db_path=db_path)
    monkeypatch.setattr(api, "settings", test_settings)
    monkeypatch.setattr(observability, "settings", test_settings)
    monkeypatch.setattr(api, "_analytics_cache", {})
    monkeypatch.setitem(api.app.dependency_overrides, api.get_conn, scratch_conn)
    with TestClient(api.app) as client:
        yield client


def _assert_error(response: Response, status: int, code: str) -> ErrorResponse:
    """Verify the shared error model, HTTP status and matching request IDs.
    Return the validated body for assertions about specific failures."""
    assert response.status_code == status
    body = ErrorResponse.model_validate(response.json())
    assert body.request_id == response.headers["X-Request-ID"]
    assert body.error.code == code
    assert body.error.message
    return body


def test_health(client: TestClient) -> None:
    """Check the frozen demo clock, DB presence and current mock setting.
    The response should also carry the request ID header."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok", "db_exists": True, "mock_llm": settings.mock_llm,
        "as_of": settings.as_of.isoformat(),
    }
    assert len(response.headers["X-Request-ID"]) == 12


def test_balance_is_header_scoped_and_uses_no_llm(client: TestClient) -> None:
    """Check that the balance lookup uses the header identity and zero LLM calls.
    A conflicting member field in the body must have no effect."""
    response = client.post(
        "/concierge/ask", headers=_MEMBER,
        json={"question": "What's my balance?", "member_id": "M-0002"},
    )
    assert response.status_code == 200
    reply = AskResponse.model_validate(response.json())
    assert reply.status == "answered"
    assert reply.trace.llm_calls == 0
    assert len(reply.trace.request_id) == 12
    assert reply.trace.request_id == response.headers["X-Request-ID"]
    lookup, = reply.tools
    assert lookup.name == "get_balance"
    assert lookup.args["member_id"] == "M-0001"


def test_concierge_runs_off_the_event_loop(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The concierge must run on a worker thread, where no event loop is running.
    A blocking LLM call on the loop would stall every other request (load test: lookups 5 ms -> 1.2 s)."""
    real_answer = api.answer
    seen: list[bool] = []

    def spy(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            seen.append(True)  # running inside the event loop: wrong
        except RuntimeError:
            seen.append(False)  # worker thread: right
        return real_answer(*args, **kwargs)

    monkeypatch.setattr(api, "answer", spy)
    response = client.post("/concierge/ask", headers=_MEMBER, json={"question": "What's my balance?"})
    assert response.status_code == 200
    assert seen == [False]


@pytest.mark.parametrize("headers", [{}, {"X-Demo-Member": "M-1"}], ids=["missing", "malformed"])
def test_invalid_member_header(client: TestClient, headers: dict[str, str]) -> None:
    """Reject missing or malformed identity headers with a 401.
    Supplying a member in the body cannot authenticate a request."""
    response = client.post(
        "/concierge/ask", headers=headers,
        json={"question": "What's my balance?", "member_id": "M-0001"},
    )
    _assert_error(response, 401, "unauthorised")


def test_unknown_member(client: TestClient) -> None:
    """Reject a validly formatted ID outside the generated member range.
    Return a 404 in the shared error shape."""
    response = client.post(
        "/concierge/ask", headers={"X-Demo-Member": "M-9999"}, json={"question": "What's my balance?"},
    )
    _assert_error(response, 404, "not_found")


def test_empty_question(client: TestClient) -> None:
    """Map body validation to HTTP 400.
    Identify the question field in the error details."""
    response = client.post("/concierge/ask", headers=_MEMBER, json={"question": ""})
    error = _assert_error(response, 400, "invalid_input")
    assert error.error.details["fields"][0]["loc"] == ["body", "question"]


@pytest.mark.parametrize(
    ("question", "status"),
    [("Show me M-0002's balance", "abstained"), ("Please cancel my booking", "handoff")],
    ids=["other-member", "cancellation"],
)
def test_concierge_guardrails(client: TestClient, question: str, status: str) -> None:
    """Check member isolation and cancellation handoff through the live workflow.
    Both paths should finish without a member lookup."""
    response = client.post("/concierge/ask", headers=_MEMBER, json={"question": question})
    assert response.status_code == 200
    reply = AskResponse.model_validate(response.json())
    assert reply.status == status
    assert reply.tools == []


def test_kpis_float_matches_the_ledger(client: TestClient, db_path: Path) -> None:
    """Validate the KPI response and reconcile float against the scratch ledger.
    Use the configured snapshot cutoff in the independent SQL total."""
    response = client.get("/tokens/kpis")
    assert response.status_code == 200
    kpis = TokenKPIs.model_validate(response.json())
    with closing(connect(db_path, readonly=True)) as conn:
        ledger_total = conn.execute(
            "SELECT SUM(amount) FROM token_tx WHERE ts < ?", (settings.as_of.isoformat(),)
        ).fetchone()[0]
    assert kpis.float_rt == ledger_total


@pytest.mark.parametrize("params", [{"limit": 0}, {"date": "0"}], ids=["limit", "date"])
def test_alerts_reject_invalid_filters(client: TestClient, params: dict[str, int | str]) -> None:
    """Validate alert filters at the HTTP boundary.
    Reject a zero limit and a date outside the ISO format."""
    _assert_error(client.get("/tokens/alerts", params=params), 400, "invalid_input")


def test_alerts_are_bounded_and_unique(client: TestClient, db_path: Path) -> None:
    """Query a day with a planted velocity case and validate the alert models.
    The analyst queue should contain at most ten distinct members."""
    with closing(connect(db_path, readonly=True)) as conn:
        day = conn.execute(
            "SELECT MIN(case_date) FROM fraud_truth WHERE pattern = ? AND is_holdout = 0", ("VELOCITY_BURST",)
        ).fetchone()[0]
    response = client.get("/tokens/alerts", params={"date": day, "limit": 10})
    assert response.status_code == 200
    alerts = TypeAdapter(list[FraudAlert]).validate_python(response.json())
    assert 0 < len(alerts) <= 10
    assert len({alert.member_id for alert in alerts}) == len(alerts)
    assert all(alert.case_date == date.fromisoformat(day) for alert in alerts)


def test_alert_cache_keeps_date_and_limit_separate(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the default alert filters and the cache key through HTTP.
    Repeating a query should skip recomputation while either filter can change independently."""
    calls: list[tuple[date, int]] = []

    def record_alerts(conn: Connection, day: date, limit: int) -> list[FraudAlert]:
        """Record each calculation that reaches the analytics loader.
        Return an empty queue so this test only measures cache behavior."""
        calls.append((day, limit))
        return []

    monkeypatch.setattr(api, "fraud_alerts", record_alerts)
    default_day = settings.as_of - timedelta(days=1)
    other_day = default_day - timedelta(days=1)
    for params in ({}, {}, {"date": other_day.isoformat()}, {"limit": 1}):
        assert client.get("/tokens/alerts", params=params).json() == []
    assert calls == [(default_day, settings.analyst_capacity), (other_day, settings.analyst_capacity), (default_day, 1)]


@pytest.mark.parametrize(
    ("path", "schema"),
    [("forecast", RedemptionForecast), ("segments", list[Segment]), ("summary", Summary)],
    ids=["forecast", "segments", "summary"],
)
def test_analytics_response_models(client: TestClient, path: str, schema: type) -> None:
    """Check that each remaining analytics endpoint returns its frozen model.
    This covers the forecast, member segments and executive summary."""
    response = client.get(f"/tokens/{path}")
    assert response.status_code == 200
    assert TypeAdapter(schema).validate_python(response.json())


def test_metrics_counts_concierge_requests(client: TestClient) -> None:
    """Check that metrics increase when the concierge records traces.
    Deterministic balance and handoff answers should add zero LLM calls."""
    before = client.get("/metrics").json()
    for question in ("What's my balance?", "Please cancel my booking"):
        assert client.post("/concierge/ask", headers=_MEMBER, json={"question": question}).status_code == 200
    response = client.get("/metrics")
    assert response.status_code == 200
    after = response.json()
    assert after["requests"] == before["requests"] + 2
    assert after["llm_calls_total"] == before["llm_calls_total"]
    assert after["latency_ms"]["p95"] is not None


def test_database_missing(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Translate a missing read-only database to a 503.
    The message should tell the operator to run the generator."""
    async def missing_conn() -> AsyncIterator[Connection]:
        """Use an absent database path inside the test scratch directory.
        Let the real DB helper raise FileNotFoundError."""
        with closing(connect(tmp_path / "missing.db", readonly=True)) as conn:
            yield conn

    monkeypatch.setitem(api.app.dependency_overrides, api.get_conn, missing_conn)
    error = _assert_error(client.get("/tokens/kpis"), 503, "internal")
    assert "run the generator" in error.error.message.lower()


def test_unexpected_failure_hides_traceback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that unexpected failures log a traceback and return a safe error.
    Verify the traceback is available to operators only."""
    def fail(conn: Connection, as_of: date) -> TokenKPIs:
        """Simulate an unexpected failure inside the analytics function.
        The diagnostic text lets the test detect accidental disclosure."""
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(api, "compute_kpis", fail)
    with caplog.at_level(logging.ERROR, logger=api.__name__):
        response = client.get("/tokens/kpis")
    error = _assert_error(response, 500, "internal")
    assert "private diagnostic" not in response.text
    assert error.request_id in caplog.text
    assert "RuntimeError: private diagnostic" in caplog.text


def test_frontend_parses() -> None:
    """Parse the Streamlit entry point as Python without launching a server.
    Catch syntax errors when running the API test module offline."""
    path = Path(__file__).resolve().parents[1] / "frontend" / "app.py"
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
