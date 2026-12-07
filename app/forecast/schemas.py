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


class PricingRange(BaseModel):
    """Mean and observed bounds across the seeded demand scenarios."""

    mean: float
    min: float
    max: float


class PricingEvaluation(BaseModel):
    """Dates and seeds used for pricing selection and held-out scoring."""

    start: date
    end: date
    tuning_start: date
    tuning_end: date
    tuning_seeds: list[int]
    seeds: list[int]
    resorts: int


class PricingCohort(BaseModel):
    """Policy metrics for a predefined group of resort-days."""

    resort_days: int
    policies: dict[str, dict[str, PricingRange]]


class PricingSummary(BaseModel):
    """Portfolio metrics, paired policy differences and demand cohorts."""

    forecast_occupancy_wape: dict[str, float]
    policies: dict[str, dict[str, PricingRange]]
    lift: dict[str, PricingRange]
    value_of_forecast: dict[str, PricingRange]
    overbooking_lift: dict[str, PricingRange]
    cohorts: dict[str, PricingCohort]


class NightlyPrice(BaseModel):
    """A proposed cash room price for one stay date."""

    stay_date: date
    price_usd: float = Field(gt=0)


class ResortPricing(BaseModel):
    """A resort's base tariff and proposed nightly price schedule."""

    base_rate_usd: float = Field(gt=0)
    average_rate_usd: float = Field(gt=0)
    discounted_nights: int = Field(ge=0)
    surcharge_nights: int = Field(ge=0)
    nightly: list[NightlyPrice]


class ResortBuffer(BaseModel):
    """Proposed extra bookings, implied full-limit risk and simulated impact."""

    rooms: int = Field(ge=0)
    capacity_percent: float = Field(ge=0)
    show_rate: float = Field(gt=0, le=1)
    show_rate_by_lead_band: list[float]
    lead_band_weights: list[float]
    walk_probability_at_limit: float = Field(ge=0, le=0.02)
    expected_walks: PricingRange
    walked: PricingRange
    net_revenue_usd: PricingRange
    extra_room_nights_sold: PricingRange


class ResortPricingRecommendation(BaseModel):
    """Pricing and inventory recommendations for one canonical resort."""

    resort_id: str
    name: str
    units: int = Field(gt=0)
    pricing: ResortPricing
    buffer: ResortBuffer


class PricingReport(BaseModel):
    """The synthetic pricing and retention artifact returned by the D1 API."""

    as_of: date
    model_version: str
    forecast_method: str
    synthetic: Literal[True]
    evaluation: PricingEvaluation
    parameters: dict[str, float]
    assumptions: dict[str, object]
    summary: PricingSummary
    resorts: list[ResortPricingRecommendation]
