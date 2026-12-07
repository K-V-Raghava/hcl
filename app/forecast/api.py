"""FastAPI routes for D1. Mount in the shared app with:

    from app.forecast.api import router as forecast_router
    app.include_router(forecast_router)

The API only reads cached pipeline artifacts (like D3's per-AS_OF cache): no model is trained
inside a request, so latency stays low and the API stays stateless (scales horizontally).
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from .config import paths
from .schemas import (BacktestMetric, ForecastHealth, ForecastPoint, Recommendation,
                      ResortForecast, ResortOutlook)

router = APIRouter(prefix="/forecast", tags=["D1 forecasting"])


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"error": {"code": code, "message": message, "details": {}}})


def _load(name: str) -> dict:
    p = paths().artifacts / f"{name}.json"
    if not p.exists():
        raise _err(503, "forecast_not_ready", "Run `python -m app.forecast.pipeline` first")
    return _cached(str(p), p.stat().st_mtime)


@lru_cache(maxsize=16)
def _cached(path: str, mtime: float) -> dict:  # mtime in the key refreshes the cache on rerun
    return json.loads(Path(path).read_text())


def _nan(v):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else v


@router.get("/health", response_model=ForecastHealth)
def health() -> ForecastHealth:
    bt = _load("backtest")
    return ForecastHealth(as_of=bt["as_of"], model_version=bt["model_version"], method=bt["method"],
                          gate_passed=bt["synthetic"]["gate"]["passed"], mode=bt["mode"],
                          generated_at=bt["generated_at"])


@router.get("/resorts", response_model=list[ResortOutlook])
def resorts(region: str | None = None) -> list[ResortOutlook]:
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
    fc = _load("forecast")
    rows = [r for r in fc["rows"] if r["property_id"] == resort_id and r["h"] <= horizon]
    if not rows:
        raise _err(404, "unknown_resort", f"No forecast for resort {resort_id}")
    pts = [ForecastPoint(stay_date=r["stay_date"], h=r["h"], occ_p10=r["occ_p10"],
                         occ_p50=r["occ_p50"], occ_p90=r["occ_p90"],
                         rooms_p50=round(r["occ_p50"] * r["units"], 1),
                         cash_revenue_usd_p50=r["cash_revenue_usd_p50"], otb_occ=r["otb_occ"],
                         ly_occ=_nan(r.get("ly_occ"))) for r in rows]
    first = rows[0]
    return ResortForecast(resort_id=resort_id, name=first["name"], region=first["region"],
                          units=int(first["units"]), as_of=fc["as_of"],
                          model_version=fc["model_version"], method=fc["method"], points=pts)


@router.get("/recommendations", response_model=list[Recommendation])
def recommendations(resort_id: str | None = None, category: str | None = None,
                    priority: str | None = None, limit: int = Query(50, ge=1, le=1000)) -> list[Recommendation]:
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
    return _load("data_quality")
