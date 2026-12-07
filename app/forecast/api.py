"""Serve the accepted occupancy and revenue bundle from disk with bounded caching.
Training dependencies stay outside the HTTP request path."""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from .config import as_of, paths, serving_bundle
from .schemas import (BacktestMetric, ForecastHealth, ForecastPoint, PricingReport, Recommendation,
                      ResortForecast, ResortOutlook)

router = APIRouter(prefix="/forecast", tags=["D1 forecasting"])


def _err(status: int, code: str, message: str) -> HTTPException:
    """Build the D1 error payload used by the HTTP routes.
    A shared FastAPI exception handler can forward the same code and message."""
    return HTTPException(status, detail={"error": {"code": code, "message": message, "details": {}}})


@lru_cache(maxsize=16)
def _cached(path: Path, modified_ns: int) -> dict:
    """Parse one JSON document per path and file modification time.
    A bounded cache lets older bundles age out after promotion."""
    return json.loads(path.read_text(encoding="utf-8"))


def _read(bundle: Path, name: str) -> dict:
    """Read one named artifact from the request's resolved version directory.
    The nanosecond modification time invalidates the parsed-file cache."""
    path = bundle / f"{name}.json"
    return _cached(path, path.stat().st_mtime_ns)


def _load(name: str) -> dict:
    """Resolve a complete accepted bundle for the platform snapshot.
    A missing, rejected, stale or inconsistent bundle produces an HTTP 503."""
    try:
        bundle = serving_bundle()
        report = _read(bundle, "backtest")
        version = report["model_version"]
        if (report["as_of"] != as_of().isoformat() or not report["synthetic"]["selection_origins"]
                or not report["synthetic"]["gate"]["passed"] or _read(bundle, "registry")["champion"] != version):
            raise ValueError("No accepted forecast for this snapshot")
        data = report if name == "backtest" else _read(bundle, name)
        if name in {"forecast", "summary", "recommendations"} and (
            data["as_of"] != report["as_of"] or data["model_version"] != version
        ):
            raise ValueError("Forecast bundle versions differ")
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _err(503, "forecast_not_ready", "Build an accepted forecast for the current snapshot.") from exc


def _nan(value: float | None) -> float | None:
    """Convert missing forecast metrics to JSON null.
    Optional historical values can be absent when a property has little history."""
    return None if value is None or math.isnan(value) else value


@router.get("/health", response_model=ForecastHealth)
def health() -> ForecastHealth:
    """Return the model and gate decision for the selected snapshot.
    Operators can verify the data date and batch profile before using its forecasts."""
    bt = _load("backtest")
    return ForecastHealth(as_of=bt["as_of"], model_version=bt["model_version"], method=bt["method"],
                          gate_passed=bt["synthetic"]["gate"]["passed"], mode=bt["mode"],
                          generated_at=bt["generated_at"])


@router.get("/resorts", response_model=list[ResortOutlook])
def resorts(region: str | None = None) -> list[ResortOutlook]:
    """Return resort-level occupancy and revenue totals.
    An optional canonical region narrows the portfolio view."""
    rows = _load("summary")["rows"]
    if region:
        rows = [r for r in rows if r["region"].lower() == region.lower()]
    return [ResortOutlook(resort_id=r["property_id"], name=r["name"], region=r["region"],
                          units=r["units"], occ_1_30=r["occ_1_30"], occ_31_60=r["occ_31_60"],
                          occ_61_90=r["occ_61_90"], occ_1_90=r["occ_1_90"],
                          ly_occ_1_90=_nan(r.get("ly_occ_1_90")),
                          cash_revenue_90d_usd=r["cash_revenue_90d_usd"],
                          room_nights_90d=r["room_nights_90d"]) for r in rows]


@router.get("/occupancy/{resort_id}", response_model=ResortForecast)
def occupancy(resort_id: str, horizon: int = Query(90, ge=1, le=90)) -> ResortForecast:
    """Read daily forecasts for one canonical resort and horizon.
    Cash amounts use USD and the occupancy ranges use fractions of room capacity."""
    fc = _load("forecast")
    rows = [r for r in fc["rows"] if r["property_id"] == resort_id and r["h"] <= horizon]
    if not rows:
        raise _err(404, "unknown_resort", f"No forecast for resort {resort_id}")
    pts = [ForecastPoint(stay_date=r["stay_date"], h=r["h"], occ_p10=r["occ_p10"],
                         occ_p50=r["occ_p50"], occ_p90=r["occ_p90"],
                         rooms_p50=round(r["occ_p50"] * r["units"], 1),
                         cash_revenue_usd_p50=r["cash_revenue_usd_p50"],
                         cash_revenue_usd_p10=r.get("cash_revenue_usd_p10"),
                         cash_revenue_usd_p90=r.get("cash_revenue_usd_p90"), otb_occ=r["otb_occ"],
                         ly_occ=_nan(r.get("ly_occ"))) for r in rows]
    first = rows[0]
    return ResortForecast(resort_id=resort_id, name=first["name"], region=first["region"],
                          units=int(first["units"]), as_of=fc["as_of"],
                          model_version=fc["model_version"], method=fc["method"], points=pts)


@router.get("/recommendations", response_model=list[Recommendation])
def recommendations(resort_id: str | None = None, category: str | None = None,
                    priority: str | None = None, limit: int = Query(50, ge=1, le=1000)) -> list[Recommendation]:
    """List proposed weekly decisions and the numbers behind them.
    Apply optional filters before enforcing the requested response limit."""
    rows = _load("recommendations")["rows"]
    if resort_id:
        rows = [r for r in rows if r["property_id"] == resort_id]
    if category:
        rows = [r for r in rows if r["category"] == category]
    if priority:
        rows = [r for r in rows if r["priority"] == priority]
    return [Recommendation(resort_id=r["property_id"], week_start=r["week_start"],
                           category=r["category"], priority=r["priority"], owner=r["owner"],
                           action=r["action"], evidence=r["evidence"], occ_p50=r["occ_p50"],
                           pace_vs_ly=_nan(r.get("pace_vs_ly"))) for r in rows[:limit]]


@router.get("/backtest", response_model=list[BacktestMetric])
def backtest_metrics() -> list[BacktestMetric]:
    """Return the held-out model scores by horizon band.
    Missing benchmark methods are omitted from the response."""
    bt = _load("backtest")
    out = []
    for track in ("public", "synthetic"):
        t = bt.get(track)
        if not t:
            continue
        for band, by_model in t["wape"].items():
            for model, w in by_model.items():
                if w is None or (isinstance(w, float) and math.isnan(w)):
                    continue
                out.append(BacktestMetric(track=track, model=model, band=band, wape=w,
                                          mae=t["mae"][band][model], rmse=t["rmse"][band][model],
                                          mape=_nan(t["mape"][band][model]), bias=t["bias"][band][model]))
    return out


@router.get("/data-quality")
def data_quality() -> dict:
    """Expose the cleaning report bundled with the accepted model.
    Counts describe the synthetic training inputs for this run."""
    return _load("data_quality")


@router.get("/pricing", response_model=PricingReport)
def pricing() -> PricingReport:
    """Return the synthetic pricing, retention and overbooking report.
    The report is an independent evaluation artifact at the forecast root."""
    try:
        return PricingReport.model_validate(_read(paths().artifacts, "pricing_report"))
    except FileNotFoundError as exc:
        raise _err(404, "pricing_report_not_found", "Run the pricing simulation to publish a report.") from exc
    except (OSError, ValueError) as exc:
        raise _err(503, "pricing_report_unavailable", "The pricing report could not be read.") from exc
