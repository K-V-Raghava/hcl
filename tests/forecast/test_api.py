import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.forecast import api


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GRI_FORECAST_ARTIFACTS", str(tmp_path))
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app), tmp_path


def _write(tmp_path):
    row = {"property_id": "R-001", "name": "GRI Coral Cove", "region": "Hawaii", "climate": "tropical",
           "stay_date": "2026-12-01", "h": 1, "units": 52, "occ_p10": 0.7, "occ_p50": 0.8,
           "occ_p90": 0.9, "otb_occ": 0.75, "ly_otb_occ": 0.7, "ly_occ": 0.78,
           "cash_revenue_usd_p50": 5000.0}
    (tmp_path / "forecast.json").write_text(json.dumps(
        {"as_of": "2026-12-01", "model_version": "v1", "method": "ensemble", "rows": [row]}))
    (tmp_path / "recommendations.json").write_text(json.dumps({"rows": [{
        "property_id": "R-001", "week_start": "2026-11-30", "category": "staffing", "priority": "low",
        "owner": "GM", "action": "Roster 3", "evidence": "x", "occ_p50": 0.8, "pace_vs_ly": None}]}))


def test_missing_artifacts_return_503_with_error_shape(client):
    c, _ = client
    r = c.get("/forecast/occupancy/R-001")
    assert r.status_code == 503
    assert r.json()["detail"]["error"]["code"] == "forecast_not_ready"


def test_occupancy_and_recommendations(client):
    c, tmp = client
    _write(tmp)
    r = c.get("/forecast/occupancy/R-001")
    assert r.status_code == 200
    body = r.json()
    assert body["points"][0]["occ_p50"] == 0.8 and body["method"] == "ensemble"
    assert c.get("/forecast/occupancy/NOPE").status_code == 404
    assert c.get("/forecast/recommendations?resort_id=R-001").json()[0]["category"] == "staffing"
