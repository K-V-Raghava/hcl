"""D1 release gate (D4 platform): run after `python -m app.forecast.pipeline [--fast]`.

Blocks a release when the forecast stops beating the baseline, when outputs are invalid, or when
prediction intervals are badly calibrated. Thresholds: evaluation/forecast_thresholds.yaml.
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from app.forecast.config import paths

TH = yaml.safe_load((Path(__file__).with_name("forecast_thresholds.yaml")).read_text())
ART = paths().artifacts


@pytest.fixture(scope="module")
def bt():
    p = ART / "backtest.json"
    if not p.exists():
        pytest.fail("No backtest.json: run `python -m app.forecast.pipeline --fast` first")
    return json.loads(p.read_text())


@pytest.fixture(scope="module")
def fc():
    return pd.DataFrame(json.loads((ART / "forecast.json").read_text())["rows"])


def _wape(track, band, model):
    return track["wape"][band][model]


def test_champion_beats_seasonal_naive_on_synthetic(bt):
    t = bt["synthetic"]
    key = "fast" if bt["mode"] == "fast" else "synthetic"
    imp = 1 - _wape(t, "all", t["method"]) / _wape(t, "all", "seasonal_naive")
    assert imp >= TH[key]["min_improvement_vs_naive"], f"improvement {imp:.1%} below gate"


def test_champion_not_worse_than_naive_at_61_to_90_days(bt):
    t = bt["synthetic"]
    assert _wape(t, "61-90", t["method"]) <= _wape(t, "61-90", "seasonal_naive")


def test_champion_beats_naive_on_real_public_data(bt):
    t = bt.get("public")
    if t is None:
        pytest.skip("public track skipped in this run")
    imp = 1 - _wape(t, "all", t["method"]) / _wape(t, "all", "seasonal_naive")
    assert imp >= TH["public"]["min_improvement_vs_naive"], f"real-data improvement {imp:.1%}"


def test_champion_bias_is_small(bt):
    t = bt["synthetic"]
    assert abs(t["bias"]["all"][t["method"]]) <= TH["validity"]["max_abs_bias"]


def test_interval_coverage_is_calibrated(bt):
    cov = bt["synthetic"]["interval_coverage_out_of_sample"]["occupancy"]
    for band, c in cov.items():
        assert TH["interval"]["min_coverage"] <= c <= TH["interval"]["max_coverage"], (band, c)


def test_forecast_output_is_valid(fc, bt):
    H = TH["validity"]["horizon_days"]
    assert fc.groupby("property_id").h.nunique().eq(H).all(), "every resort has 90 days"
    for c in ("occ_p10", "occ_p50", "occ_p90", "cash_revenue_usd_p50"):
        assert fc[c].notna().all(), c
    assert fc.occ_p50.between(0, 1).all()
    assert (fc.occ_p10 <= fc.occ_p50 + 1e-9).all() and (fc.occ_p50 <= fc.occ_p90 + 1e-9).all()
    assert (fc.cash_revenue_usd_p50 >= 0).all()
    first = pd.to_datetime(fc.stay_date).min()
    assert str(first.date()) == bt["as_of"], "forecast starts on the AS_OF date"


def test_champion_registered(bt):
    reg = json.loads((ART / "registry.json").read_text())
    versions = [v["version"] for v in reg["versions"]]
    assert bt["model_version"] in versions
    assert reg["champion"] is not None, "no model version has passed the gate"
    assert np.isfinite(bt["synthetic"]["wape"]["all"][bt["method"]])
