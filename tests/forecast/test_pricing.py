"""Check pricing guardrails, offline customer accounting and the read-only report API."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scipy.stats import binom

from app.forecast import api
from app.forecast.pricing import Guests, PriceRule, expected_walks, max_buffer, nightly_prices, simulate


def test_price_bounds_and_step_cap_at_cent_precision() -> None:
    """Push rates toward both tariff limits with large forecast and pace changes.
    Verify the first quote and every later quote obey the step cap after rounding."""
    base = np.array([173.99, 313.47])
    occupancy = np.array([[0.0] * 25 + [1.0] * 25, [1.0] * 25 + [0.0] * 25])
    pace = np.where(occupancy == 0, -0.50, 0.50)
    quotes = nightly_prices(base, occupancy, pace, np.zeros_like(occupancy), PriceRule(4, 2, 0.1, 0.82))
    cents = np.rint(100 * quotes).astype(int)
    tariff = np.rint(100 * base[:, None]).astype(int)
    previous = np.column_stack((tariff, cents[:, :-1]))
    assert (100 * cents >= 80 * tariff).all()
    assert (100 * cents <= 135 * tariff).all()
    assert (100 * cents >= 90 * previous).all()
    assert (100 * cents <= 110 * previous).all()
    assert cents.min(axis=1).tolist() == ((80 * tariff[:, 0] + 99) // 100).tolist()
    assert cents.max(axis=1).tolist() == (135 * tariff[:, 0] // 100).tolist()


def test_missing_pace_is_neutral_and_uncertainty_lowers_quote() -> None:
    """Compare identical demand inputs with distinct forecast signal quality.
    Missing year-ago pace contributes zero and interval width reduces the quote."""
    base = np.array([200.0, 200.0])
    occupancy = np.array([[0.82, 0.82], [0.82, 0.82]])
    pace = np.array([[np.nan, np.nan], [0.0, 0.05]])
    width = np.array([[0.0, 0.1], [0.0, 0.0]])
    quotes = nightly_prices(base, occupancy, pace, width, PriceRule(1, 0.1, 0.1, 0.82))
    np.testing.assert_array_equal(quotes, [[200.0, 198.0], [200.0, 201.0]])


def test_tuning_rows_exclude_holdout_outcomes() -> None:
    """Place a complete overlapping fold and a partial fold beside the last eligible fold.
    Altering outcomes in the evaluation fold cannot change the pricing tuning inputs."""
    pytest.importorskip("holidays")
    from evaluation.pricing_sim import HORIZON, tuning_rows

    start = pd.Timestamp("2026-12-01")
    origin = pd.Timestamp("2026-09-01")
    folds = []
    for offset, length in ((0, HORIZON), (1, HORIZON), (-1, 10)):
        shifted = origin + pd.Timedelta(days=offset)
        days = pd.date_range(shifted + pd.Timedelta(days=1), periods=length)
        folds.append(pd.DataFrame({"origin": shifted, "stay_date": days, "y_occ": 0.7}))
    predictions = pd.concat(folds, ignore_index=True)
    before = tuning_rows(predictions, start)
    predictions.loc[predictions.stay_date.ge(start), "y_occ"] = 9.0
    after = tuning_rows(predictions, start)
    pd.testing.assert_frame_equal(before, after)
    assert len(before) == HORIZON and before.stay_date.max() < start
    assert before.origin.unique().tolist() == [origin.to_datetime64()]


def test_tuning_intervals_ignore_outcomes_after_prediction_cutoff() -> None:
    """Prepare pricing inputs with a historical interval fold and a later scoring fold.
    Later observed outcomes cannot influence the uncertainty used at the tuning origin."""
    pytest.importorskip("holidays")
    from evaluation.pricing_sim import _training_forecast

    start = pd.Timestamp("2026-12-01")
    origin = pd.Timestamp("2026-09-01")
    folds = []
    for cutoff in (origin - pd.Timedelta(days=90), origin - pd.Timedelta(days=2), origin):
        horizons = np.arange(1, 91)
        days = cutoff + pd.to_timedelta(horizons, unit="D")
        folds.append(pd.DataFrame({
            "origin": cutoff, "stay_date": days, "h": horizons, "property_id": "R-HI-01",
            "units": 52, "otb_occ": 0.5, "lgbm_residual": 0.5, "y_occ": 0.6,
        }))
    predictions = pd.concat(folds, ignore_index=True)
    bookings = pd.DataFrame({"created_at": pd.to_datetime([]), "cancelled_at": pd.to_datetime([]),
                             "check_in": pd.to_datetime([]), "nights": np.array([], dtype=int),
                             "property_id": pd.Series(dtype=str)})
    before = _training_forecast(predictions, bookings, start)
    predictions.loc[predictions.stay_date.gt(origin), "y_occ"] = 0.98
    after = _training_forecast(predictions, bookings, start)
    np.testing.assert_allclose(before.occ_p90, 0.6)
    pd.testing.assert_frame_equal(before.drop(columns="y_occ"), after.drop(columns="y_occ"))


def test_retention_and_room_night_accounting() -> None:
    """Create one booked, walked, denied and priced-out customer on a one-room night.
    Include a second night with a retained voluntary cancellation and a vacant room."""
    guests = Guests(
        day=np.array([0, 0, 0, 0, 1]), cash=np.array([True, False, False, True, True]),
        price_draw=np.array([0.1, 0.9, 0.9, 0.99, 0.1]),
        shows=np.array([True, True, True, True, False]),
        retention_draw=np.array([0.1, 0.75, 0.75, 0.75, 0.1]),
    )
    result = simulate(guests, np.array([1, 1]), np.array([100.0, 100.0]),
                      np.array([100.0, 100.0]), np.array([1, 0]))
    for name in ("walked", "denied", "priced_out"):
        np.testing.assert_array_equal(result[name], [1, 0])
        np.testing.assert_array_equal(result[f"lost_{name}"], [1, 0])
    np.testing.assert_array_equal(result["booked"], [1, 1])
    np.testing.assert_array_equal(result["customers_retained"], [1, 1])
    np.testing.assert_array_equal(result["requests"], [4, 1])
    np.testing.assert_array_equal(result["unsold_room_nights"], [0, 1])
    np.testing.assert_array_equal(result["cash_revenue_usd"], [100.0, 0.0])
    zero_buffer = simulate(guests, np.array([1, 1]), np.array([100.0, 100.0]),
                           np.array([100.0, 100.0]), np.array([0, 0]))
    assert zero_buffer["walked"].sum() == 0
    assert zero_buffer["denied"].tolist() == [2, 0]


@pytest.mark.parametrize(("capacity", "show_rate"), [(40, 0.80), (180, 0.95), (52, 1.0)])
def test_buffer_is_the_largest_safe_value(capacity: int, show_rate: float) -> None:
    """Compare the selected integer buffer and its successor against the risk bound.
    Check expected walks against a direct sum of binomial probabilities."""
    buffer = max_buffer(capacity, show_rate)
    bookings = capacity + buffer
    assert binom.sf(capacity, bookings, show_rate) <= 0.02
    assert binom.sf(capacity, bookings + 1, show_rate) > 0.02
    arrivals = np.arange(capacity + 1, bookings + 1)
    direct = ((arrivals - capacity) * binom.pmf(arrivals, bookings, show_rate)).sum()
    result = expected_walks(np.array([capacity]), np.array([bookings]), np.array([show_rate]))
    assert result[0] == pytest.approx(direct)


def test_pricing_api_returns_report_and_clean_missing_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read a temporary pricing artifact through the mounted router.
    Missing and damaged artifacts have distinct HTTP errors."""
    monkeypatch.setenv("GRI_FORECAST_ARTIFACTS", str(tmp_path))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    response = client.get("/forecast/pricing")
    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "pricing_report_not_found"
    artifact = tmp_path / "pricing_report.json"
    metric = {"mean": 1.0, "min": 0.0, "max": 2.0}
    artifact.write_text(json.dumps({
        "as_of": "2026-12-01", "model_version": "test-v1", "forecast_method": "lgbm_residual", "synthetic": True,
        "evaluation": {"start": "2026-12-01", "end": "2027-02-28", "tuning_start": "2026-09-02",
                       "tuning_end": "2026-11-30", "tuning_seeds": [1, 2], "seeds": [3, 4, 5, 6, 7], "resorts": 1},
        "assumptions": {}, "parameters": {"target": 0.82},
        "summary": {"forecast_occupancy_wape": {"lgbm_residual": 0.04},
                    "policies": {"dynamic_lgbm": {"walked": metric}}, "lift": {}, "value_of_forecast": {},
                    "overbooking_lift": {}, "cohorts": {}},
        "resorts": [{
            "resort_id": "R-HI-01", "name": "GRI Coral Cove", "units": 52,
            "pricing": {"base_rate_usd": 300, "average_rate_usd": 290, "discounted_nights": 1,
                        "surcharge_nights": 0, "nightly": [{"stay_date": "2026-12-01", "price_usd": 290}]},
            "buffer": {"rooms": 2, "capacity_percent": 100 * 2 / 52, "show_rate": 0.8,
                       "show_rate_by_lead_band": [0.8], "lead_band_weights": [1],
                       "walk_probability_at_limit": 0.01, "expected_walks": metric, "walked": metric,
                       "net_revenue_usd": metric, "extra_room_nights_sold": metric},
        }],
    }), encoding="utf-8")
    response = client.get("/forecast/pricing")
    assert response.status_code == 200
    assert response.json()["resorts"][0]["pricing"]["nightly"][0]["price_usd"] == 290
    assert response.json()["resorts"][0]["buffer"]["rooms"] == 2
    assert response.json()["resorts"][0]["buffer"]["capacity_percent"] == pytest.approx(100 * 2 / 52)
    assert response.json()["summary"]["policies"]["dynamic_lgbm"]["walked"] == metric
    artifact.write_text("{", encoding="utf-8")
    response = client.get("/forecast/pricing")
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["code"] == "pricing_report_unavailable"
