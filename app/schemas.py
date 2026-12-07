"""Shared data contracts (Pydantic) for the API, the concierge and token analytics.
Frozen contracts: every module builds against these, so changes need a team review."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

# Question types the concierge router can assign. Pure lookups (balance, availability) use templates.
Intent = Literal["balance", "availability", "token_use", "upgrade", "policy", "handoff", "out_of_scope"]
Status = Literal["answered", "abstained", "handoff"]
ErrorCode = Literal["invalid_input", "unauthorised", "not_found", "llm_timeout", "llm_invalid_output", "internal"]


# ---------- Concierge (D2) ----------
class AskRequest(BaseModel):
    """A member's question. Identity comes from the X-Demo-Member header, never from this body."""

    question: str = Field(min_length=1, max_length=1000)
    session_id: str | None = Field(default=None, max_length=64)


class Evidence(BaseModel):
    """One retrieved policy chunk, as returned by search_policies()."""

    chunk_id: str
    doc_title: str
    section: str
    version: str
    text: str
    score: float  # higher is better (BM25 is negated so all rankers agree)


class Citation(BaseModel):
    """A policy claim's source; `quote` must appear word for word in the chunk's text."""

    chunk_id: str
    doc_title: str
    section: str
    version: str
    quote: str


class ToolResult(BaseModel):
    """One read-only lookup the concierge ran, shown to the user as evidence."""

    name: str
    args: dict
    result: dict


class Trace(BaseModel):
    """Per-request observability: where time went, LLM usage and estimated cost."""

    request_id: str
    total_ms: float
    stage_ms: dict[str, float]
    llm_calls: int
    tokens_in: int
    tokens_out: int
    est_cost_usd: float | None  # None until token prices are configured
    model: str


class AskResponse(BaseModel):
    """The concierge's answer, with its evidence and trace."""

    status: Status
    answer: str
    intent: Intent
    citations: list[Citation] = []
    tools: list[ToolResult] = []
    reason: str | None = None  # why it abstained or handed off
    mock: bool = False  # True when MOCK_LLM produced any part of the answer
    trace: Trace


# ---------- Token analytics (D3) ----------
class TokenKPIs(BaseModel):
    """Headline token-economy numbers as of a date."""

    as_of: date
    float_rt: int
    est_exposure_usd: float  # float x cost per RT; an estimate, not an accounting liability
    redemptions_last_month_rt: int
    redemption_rate: float | None  # net redeemed / net issued, trailing 12 months
    earn_burn_ratio: float | None  # earned / net redeemed, trailing 12 months
    top10_concentration: float | None  # top-10 wallet balances / float


class MonthPoint(BaseModel):
    month: str  # "2026-11"
    redeemed_rt: int


class RedemptionForecast(BaseModel):
    history: list[MonthPoint]
    projection: list[MonthPoint]
    method: str
    wape: float | None = None


class FraudAlert(BaseModel):
    """One member-day in the analyst review queue."""

    member_id: str
    case_date: date
    score: float
    reasons: list[str]  # reason codes, e.g. ["VELOCITY_BURST"]
    evidence_tx_ids: list[str]


class Segment(BaseModel):
    name: str
    members: int
    share: float
    avg_balance_rt: float
    action: str


class Summary(BaseModel):
    """Executive summary built from computed numbers (template now, LLM optional later)."""

    text: str
    numbers: dict[str, float]
    mock: bool = False


# ---------- Errors ----------
class ErrorBody(BaseModel):
    code: ErrorCode
    message: str
    details: dict = {}


class ErrorResponse(BaseModel):
    """The one error shape every endpoint returns."""

    error: ErrorBody
    request_id: str
