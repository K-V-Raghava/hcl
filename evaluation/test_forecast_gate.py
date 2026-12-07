"""Check held-out D1 scores and the serialized bundle selected for deployment.
Run the synthetic pipeline first and use the same GRI_FORECAST_ARTIFACTS for this gate."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from app.forecast.config import as_of, load_config, serving_bundle

TH = yaml.safe_load(Path(__file__).with_name("forecast_thresholds.yaml").read_text())


@pytest.fixture(scope="module")
def bundle() -> Path:
    """Resolve one immutable bundle for every assertion in this gate.
    Pinning a path prevents another batch from switching versions between tests."""
    result = serving_bundle()
    if not (result / "backtest.json").is_file():
        pytest.fail("No backtest report. Run the synthetic forecast pipeline and select its artifact root.")
    return result


@pytest.fixture(scope="module")
def bt(bundle: Path) -> dict:
    """Load the report containing the selection dates, held-out dates and metrics.
    The gate checks stored values after serialization."""
    return json.loads((bundle / "backtest.json").read_text())


def _wape(track: dict, band: str, model: str) -> float:
    """Read the selected model's weighted absolute percentage error for one band.
    Baseline and champion use the same scored resort-days."""
    return track["wape"][band][model]


def test_selection_precedes_scoring(bt: dict) -> None:
    """Require a chronological gap long enough to observe all selection outcomes.
    An old report scored on the model-selection forecasts cannot satisfy this gate."""
    track = bt["synthetic"]
    assert track.get("selection_origins"), "missing independent model selection dates"
    selection_end = pd.Timestamp(max(track["selection_origins"])) + pd.Timedelta(days=TH["validity"]["horizon_days"])
    assert selection_end <= pd.Timestamp(min(track["origins"]))
    assert track["rows_scored"] == len(track["origins"]) * len(bt["resort_ids"]) * TH["validity"]["horizon_days"]


def test_champion_beats_seasonal_naive_on_synthetic(bt: dict) -> None:
    """Check the held-out improvement over same-weekday-last-year occupancy.
    Fast and full candidates have their own minimum improvement."""
    track = bt["synthetic"]
    profile = "fast" if bt["mode"] == "fast" else "synthetic"
    improvement = 1 - _wape(track, "all", track["method"]) / _wape(track, "all", "seasonal_naive")
    assert improvement >= TH[profile]["min_improvement_vs_naive"], f"improvement {improvement:.1%} below gate"


def test_champion_not_worse_than_naive_at_61_to_90_days(bt: dict) -> None:
    """Check long-range accuracy independently of the whole-horizon average.
    Good first-week predictions must not hide a poor final month."""
    track = bt["synthetic"]
    assert _wape(track, "61-90", track["method"]) <= _wape(track, "61-90", "seasonal_naive")


def test_champion_bias_is_small(bt: dict) -> None:
    """Limit the signed room-night error for the selected occupancy model.
    This catches systematic under- or overforecasting on held-out stays."""
    track = bt["synthetic"]
    assert abs(track["bias"]["all"][track["method"]]) <= TH["validity"]["max_abs_bias"]


def test_interval_coverage_is_calibrated(bt: dict) -> None:
    """Check nominal occupancy interval coverage for every configured horizon band.
    Missing bands fail even if the entries that are present look calibrated."""
    coverage = bt["synthetic"]["interval_coverage_out_of_sample"]["occupancy"]
    assert set(coverage) == {f"{lo}-{hi}" for lo, hi in load_config()["horizon_bands"]}
    for band, value in coverage.items():
        assert TH["interval"]["min_coverage"] <= value <= TH["interval"]["max_coverage"], (band, value)


def test_forecast_output_is_valid(bundle: Path, bt: dict) -> None:
    """Check the exported grid, snapshot date and both sets of forecast intervals.
    Every expected resort appears exactly once on each of the next 90 dates."""
    forecast = json.loads((bundle / "forecast.json").read_text())
    assert forecast["as_of"] == bt["as_of"] == as_of().isoformat()
    assert forecast["model_version"] == bt["model_version"]
    fc = pd.DataFrame(forecast["rows"])
    horizon = TH["validity"]["horizon_days"]
    assert len(fc) and not fc.duplicated(["property_id", "h"]).any()
    assert fc.property_id.str.fullmatch(r"R-[A-Z]+-[0-9]{2}").all()
    assert set(fc.property_id) == set(bt["resort_ids"])
    assert fc.h.between(1, horizon).all() and fc.groupby("property_id").size().eq(horizon).all()
    expected_days = pd.Timestamp(as_of()) + pd.to_timedelta(fc.h - 1, unit="D")
    assert fc.stay_date.eq(expected_days.dt.strftime("%Y-%m-%d")).all()
    for prefix in ("occ", "cash_revenue_usd"):
        values = fc[[f"{prefix}_p10", f"{prefix}_p50", f"{prefix}_p90"]].to_numpy()
        assert np.isfinite(values).all() and (values >= 0).all()
        assert (np.diff(values, axis=1) >= 0).all()
        if prefix == "occ":
            assert (values <= 1).all()


def test_champion_registered(bundle: Path, bt: dict) -> None:
    """Require the served candidate, registry entry and fitted models to agree.
    A previously accepted model cannot vouch for a different batch."""
    registry = json.loads((bundle / "registry.json").read_text())
    version = bt["model_version"]
    assert registry["champion"] == version
    assert any(row["version"] == version and row["gate_passed"] for row in registry["versions"])
    assert bt["synthetic"]["gate"]["passed"]
    model_dir = bundle / "models" / version
    assert json.loads((model_dir / "metadata.json").read_text())["version"] == version
    for name in ("occupancy_lgbm.txt", "revenue_lgbm.txt"):
        assert (model_dir / name).stat().st_size > 0
    for name in ("summary", "recommendations"):
        data = json.loads((bundle / f"{name}.json").read_text())
        assert data["model_version"] == version and data["as_of"] == bt["as_of"]
