"""Tests for the shared skeleton: schema, DB helpers, LLM wrapper (mock mode), tracer and contracts.
Offline and self-contained: every database lives in pytest's tmp_path."""
from __future__ import annotations

import dataclasses
import sqlite3

import pytest
from pydantic import BaseModel, ValidationError

from app import observability
from app.agent import llm_client
from app.config import settings
from app.db import connect, init_db
from app.schemas import AskRequest, Trace

TABLES = {"partners", "resorts", "members", "availability", "bookings", "token_tx", "fraud_truth", "chunks", "chunks_fts"}


def test_init_db_creates_all_tables_and_is_idempotent(tmp_path):
    """init_db builds every table once and can run again without errors."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    init_db(conn)  # second run must be a no-op
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}
    assert TABLES <= names


def test_fts5_search_works(tmp_path):
    """FTS5 is compiled into this SQLite build and ranks a matching chunk."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    conn.execute("INSERT INTO chunks_fts(chunk_id, title, section, text) VALUES (?, ?, ?, ?)",
                 ("cancellation-2.0#standard-refund", "Cancellation", "Standard refund", "Full refund up to 14 days before"))
    row = conn.execute("SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts)", ('"refund"',)).fetchone()
    assert row["chunk_id"] == "cancellation-2.0#standard-refund"


def test_check_constraints_reject_bad_rows(tmp_path):
    """The schema rejects an unknown tier and a zero-amount transaction."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO members VALUES ('M-9999','x','x','Hawaii','Platinum','2024-01-01',1,NULL)")
    conn.execute("INSERT INTO members VALUES ('M-0001','x','x','Hawaii','Member','2024-01-01',1,NULL)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO token_tx(tx_id, member_id, ts, type, amount, device_id, channel) "
                     "VALUES ('T-00000001','M-0001','2026-01-01T00:00:00','earn',0,'d1','web')")


def test_readonly_connection_blocks_writes(tmp_path):
    """connect(readonly=True) can read but any write raises."""
    path = tmp_path / "t.db"
    init_db(connect(path))
    ro = connect(path, readonly=True)
    assert ro.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO partners VALUES ('P-01', 'x')")


def test_readonly_missing_db_raises(tmp_path):
    """Read-only open of a missing file fails clearly instead of creating an empty DB."""
    with pytest.raises(FileNotFoundError):
        connect(tmp_path / "missing.db", readonly=True)


class Label(BaseModel):
    intent: str


def test_llm_mock_returns_validated_reply(monkeypatch):
    """Mock mode returns the caller's mock, validated, labelled mock and counted."""
    monkeypatch.setattr(llm_client, "settings", dataclasses.replace(settings, mock_llm=True))
    before = llm_client.call_count()
    result = llm_client.complete_json("system", "question", Label, lambda: {"intent": "policy"})
    assert result.data.intent == "policy" and result.mock and result.model == "mock"
    assert result.tokens_in > 0 and result.tokens_out > 0
    assert llm_client.call_count() == before + 1


def test_llm_invalid_output_raises(monkeypatch):
    """Output that fails the schema raises LLMError (the caller then hands off to a human)."""
    monkeypatch.setattr(llm_client, "settings", dataclasses.replace(settings, mock_llm=True))
    with pytest.raises(llm_client.LLMError):
        llm_client.complete_json("s", "u", Label, lambda: {"wrong": 1})


def test_llm_without_provider_raises(monkeypatch):
    """With mock off and no provider wired, the wrapper fails loudly, never silently."""
    monkeypatch.setattr(llm_client, "settings", dataclasses.replace(settings, mock_llm=False, llm_provider=""))
    with pytest.raises(llm_client.LLMError):
        llm_client.complete_json("s", "u", Label, lambda: {"intent": "x"})


class _FakeReply:
    """A stand-in for an httpx response: a status code and a JSON body."""

    def __init__(self, status_code: int, body: dict | None = None):
        self.status_code, self._body = status_code, body or {}

    def json(self) -> dict:
        return self._body


def _provider(monkeypatch, replies: list[_FakeReply]) -> list[dict]:
    """Switch the wrapper to OpenRouter with a fake key and queue fake replies; return the sent bodies.
    No network: httpx.post is replaced, so the tests stay offline."""
    sent: list[dict] = []
    fake = dataclasses.replace(settings, mock_llm=False, llm_provider="openrouter", llm_api_key="test-key",
                               llm_model="test/model")
    monkeypatch.setattr(llm_client, "settings", fake)
    monkeypatch.setattr(llm_client.time, "sleep", lambda _: None)

    def post(url, json, headers, timeout):
        sent.append(json)
        return replies.pop(0)

    monkeypatch.setattr(llm_client.httpx, "post", post)
    return sent


def test_provider_reply_is_validated_with_usage(monkeypatch):
    """A provider reply is parsed, validated and carries the provider's token usage.
    The request asks for a strict JSON schema and providers that don't keep prompts."""
    body = {"model": "test/model", "choices": [{"message": {"content": '{"intent": "policy"}'}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 5}}
    sent = _provider(monkeypatch, [_FakeReply(200, body)])
    result = llm_client.complete_json("s", "u", Label, lambda: {"intent": "balance"})
    assert result.data.intent == "policy" and not result.mock
    assert (result.tokens_in, result.tokens_out) == (50, 5)
    schema = sent[0]["response_format"]["json_schema"]
    assert schema["strict"] and schema["schema"]["additionalProperties"] is False
    assert sent[0]["provider"] == {"data_collection": "deny"}


def test_provider_retries_once_then_fails(monkeypatch):
    """A 429 is retried once; two in a row raise LLMError instead of looping.
    Content that isn't JSON also raises, so the concierge hands off."""
    ok = {"choices": [{"message": {"content": '{"intent": "upgrade"}'}}]}
    _provider(monkeypatch, [_FakeReply(429), _FakeReply(200, ok)])
    assert llm_client.complete_json("s", "u", Label, lambda: {}).data.intent == "upgrade"
    _provider(monkeypatch, [_FakeReply(429), _FakeReply(503)])
    with pytest.raises(llm_client.LLMError):
        llm_client.complete_json("s", "u", Label, lambda: {})
    _provider(monkeypatch, [_FakeReply(200, {"choices": [{"message": {"content": "not json"}}]})])
    with pytest.raises(llm_client.LLMError):
        llm_client.complete_json("s", "u", Label, lambda: {})


def test_code_time_excludes_the_llm_stage():
    """Code time is end-to-end minus the LLM stage, so a slow model doesn't hide slow code.
    The Ops tab and the gate report show it next to total latency."""
    tracer = observability.Tracer("req-code")
    with tracer.stage("llm"):
        sum(range(100_000))
    trace = tracer.finish("answered")
    assert observability.code_ms(trace) == round(trace.total_ms - trace.stage_ms["llm"], 2)
    assert observability.code_ms(trace) < trace.total_ms


def test_tracer_records_stages_and_metrics():
    """A Tracer times stages, counts LLM tokens and feeds the metrics window."""
    tracer = observability.Tracer("req-1")
    with tracer.stage("search"):
        sum(range(1000))
    tracer.add_llm(100, 20, "mock")
    trace = tracer.finish("answered")
    assert isinstance(trace, Trace) and "search" in trace.stage_ms
    assert trace.llm_calls == 1 and trace.tokens_in == 100
    summary = observability.METRICS.summary()
    assert summary["requests"] >= 1 and summary["by_status"]["answered"] >= 1


def test_metrics_counters_and_http_routes():
    """Counters add up and per-route HTTP stats report count, percentiles and error classes."""
    metrics = observability.Metrics(window=3)
    metrics.incr("cache_hit:policy")
    metrics.incr("cache_hit:policy", 2)
    for ms, code in [(10.0, 200), (20.0, 404), (30.0, 500), (40.0, 200)]:  # window 3 keeps the last three
        metrics.record_http("/tokens/kpis", code, ms)
    summary = metrics.summary()
    assert summary["counters"] == {"cache_hit:policy": 3}
    assert summary["http"]["/tokens/kpis"] == {"count": 3, "p50_ms": 30.0, "p95_ms": 40.0,
                                                "errors_4xx": 1, "errors_5xx": 1}
    assert summary["uptime_s"] >= 0 and summary["cpu_s"] > 0 and summary["threads"] >= 1


def test_mock_latency_simulates_a_provider(monkeypatch):
    """MOCK_LLM_LATENCY_MS makes a mock call wait like a real provider (for capacity tests)."""
    waits: list[float] = []
    monkeypatch.setattr(llm_client.time, "sleep", waits.append)
    monkeypatch.setattr(llm_client, "settings", dataclasses.replace(settings, mock_llm=True, mock_llm_latency_ms=300))
    llm_client.complete_json("s", "u", Label, lambda: {"intent": "policy"})
    assert waits == [0.3]


def test_estimate_cost_uses_configured_prices(monkeypatch):
    """Cost is None without prices and tokens x price when prices are set."""
    monkeypatch.setattr(observability, "settings", dataclasses.replace(settings, price_in_per_m=None, price_out_per_m=None))
    assert observability.estimate_cost(1000, 1000) is None
    monkeypatch.setattr(observability, "settings", dataclasses.replace(settings, price_in_per_m=1.0, price_out_per_m=4.0))
    assert observability.estimate_cost(1_000_000, 500_000) == 3.0


def test_percentile_nearest_rank():
    assert observability._percentile([10, 20, 30, 40], 0.5) == 20
    assert observability._percentile([10, 20, 30, 40], 0.95) == 40
    assert observability._percentile([], 0.5) is None


def test_ask_request_validates_question():
    """Empty or oversized questions are rejected before any work is done."""
    with pytest.raises(ValidationError):
        AskRequest(question="")
    with pytest.raises(ValidationError):
        AskRequest(question="x" * 1001)
    assert AskRequest(question="What is my balance?").question


def test_frozen_clock():
    """Everyone builds against the same 'today'."""
    assert settings.as_of.isoformat() == "2026-12-01"
