"""Define the occupancy, cash revenue and recommendation contracts for the D1 router."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


class ForecastPoint(BaseModel):
    stay_date: date
    h: int = Field(ge=1, le=90, description="days ahead of the forecast origin")
    occ_p10: float = Field(ge=0, le=1)
    occ_p50: float = Field(ge=0, le=1, description="central occupancy point estimate")
    occ_p90: float = Field(ge=0, le=1)
    rooms_p50: float
    cash_revenue_usd_p50: float = Field(ge=0, description="central cash-revenue point estimate in USD")
    cash_revenue_usd_p10: float | None = Field(default=None, ge=0)
    cash_revenue_usd_p90: float | None = Field(default=None, ge=0)
    otb_occ: float = Field(description="share of rooms already booked at the origin")
    ly_occ: float | None = Field(None, description="actual occupancy same weekday last year")


class ResortForecast(BaseModel):
    resort_id: str
    name: str
    region: str
    units: int
    as_of: date
    model_version: str
    method: str
    points: list[ForecastPoint]


class ResortOutlook(BaseModel):
    resort_id: str
    name: str
    region: str
    units: int
    occ_1_30: float
    occ_31_60: float
    occ_61_90: float
    occ_1_90: float
    ly_occ_1_90: float | None
    cash_revenue_90d_usd: float
    room_nights_90d: int


class Recommendation(BaseModel):
    resort_id: str
    week_start: date
    category: Literal["pricing", "inventory", "staffing", "risk"]
    priority: Literal["high", "medium", "low"]
    owner: str
    action: str
    evidence: str
    occ_p50: float
    pace_vs_ly: float | None = None


class BacktestMetric(BaseModel):
    track: Literal["public", "synthetic"]
    model: str
    band: str
    wape: float
    mae: float
    rmse: float
    mape: float | None
    bias: float


class ForecastHealth(BaseModel):
    as_of: date
    model_version: str
    method: str
    gate_passed: bool
    mode: str
    generated_at: str
