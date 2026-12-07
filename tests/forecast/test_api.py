"""Exercise the read-only D1 API against temporary, synthetic versioned artifacts."""
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.forecast import api

ClientFixture = tuple[TestClient, Path]


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClientFixture:
    """Mount the forecast router with a private artifact directory for this test.
    The tests exercise HTTP validation and caching without training or network access."""
    monkeypatch.setenv("GRI_FORECAST_ARTIFACTS", str(tmp_path))
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app), tmp_path


def _write(tmp_path: Path, version: str = "v1", occupancy: float = 0.8) -> None:
    """Write one approved synthetic resort and recommendation.
    A versioned fixture can also be used to test a serving-pointer switch."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    metadata = {"as_of": "2026-12-01", "model_version": version}
    row = {"property_id": "R-HI-01", "name": "GRI Coral Cove", "region": "Hawaii", "climate": "tropical",
           "stay_date": "2026-12-01", "h": 1, "units": 52, "occ_p10": 0.7, "occ_p50": occupancy,
           "occ_p90": 0.9, "otb_occ": 0.75, "ly_otb_occ": 0.7, "ly_occ": 0.78,
           "cash_revenue_usd_p10": 4500.0, "cash_revenue_usd_p50": 5000.0, "cash_revenue_usd_p90": 5500.0}
    (tmp_path / "registry.json").write_text(json.dumps({"champion": version}))
    (tmp_path / "backtest.json").write_text(json.dumps({**metadata, "synthetic": {
        "selection_origins": ["2026-04-08"], "gate": {"passed": True}}}))
    (tmp_path / "forecast.json").write_text(json.dumps({**metadata, "method": "ensemble", "rows": [row]}))
    (tmp_path / "recommendations.json").write_text(json.dumps({**metadata, "rows": [{
        "property_id": "R-HI-01", "week_start": "2026-11-30", "category": "staffing", "priority": "low",
        "owner": "GM", "action": "Roster 3", "evidence": "x", "occ_p50": occupancy, "pace_vs_ly": None}]}))


def test_missing_artifacts_return_503_with_error_shape(client: ClientFixture) -> None:
    """Request a forecast when no candidate bundle is available.
    Callers get a service-unavailable response they can present in the dashboard."""
    c, _ = client
    response = c.get("/forecast/occupancy/R-HI-01")
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["code"] == "forecast_not_ready"


def test_occupancy_and_recommendations(client: ClientFixture) -> None:
    """Read the approved daily occupancy, cash range and weekly action.
    Unknown resorts return a distinct error from a missing artifact bundle."""
    c, tmp = client
    _write(tmp)
    response = c.get("/forecast/occupancy/R-HI-01")
    assert response.status_code == 200
    body = response.json()
    assert body["points"][0]["occ_p50"] == 0.8 and body["method"] == "ensemble"
    assert body["points"][0]["cash_revenue_usd_p90"] == 5500
    assert c.get("/forecast/occupancy/NOPE").status_code == 404
    assert c.get("/forecast/recommendations?resort_id=R-HI-01").json()[0]["category"] == "staffing"


def test_cache_follows_version_and_rejects_mixed_or_stale_bundle(client: ClientFixture) -> None:
    """Move the serving pointer between complete snapshots and then corrupt its metadata.
    Readers pick up the new data, and a stale date or mixed version cannot be served."""
    c, tmp = client
    for version, occupancy in (("v1", 0.8), ("v2", 0.9)):
        bundle = tmp / "runs" / version
        _write(bundle, version, occupancy)
        (tmp / "current.json").write_text(json.dumps({"version": version}))
        reply = c.get("/forecast/occupancy/R-HI-01")
        assert reply.json()["points"][0]["occ_p50"] == occupancy
    report = bundle / "backtest.json"
    accepted = json.loads(report.read_text())
    for change in ({"as_of": "2026-12-02"}, {"model_version": "v3"},
                   {"synthetic": {"selection_origins": ["2026-04-08"], "gate": {"passed": False}}}):
        report.write_text(json.dumps({**accepted, **change}))
        assert c.get("/forecast/occupancy/R-HI-01").status_code == 503
    report.write_text("{")
    assert c.get("/forecast/occupancy/R-HI-01").status_code == 503


def test_streamlit_page_reaches_api_without_backend_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Navigate from the actual Streamlit entry point into D1 with its backend package unavailable.
    The page must reach the HTTP endpoint even when frontend/app.py shadows the package."""
    import sys

    import httpx
    from streamlit.testing.v1 import AppTest

    calls = []

    def unavailable(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        """Record the URL and emulate an unavailable API without a network call.
        A rendered 503 proves the page reached its HTTP client after import."""
        calls.append(request.url.path)
        return httpx.Response(503, json={})

    monkeypatch.setitem(sys.modules, "app.forecast.config", None)
    monkeypatch.setitem(sys.modules, "frontend.app", None)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unavailable)
    entry = Path(__file__).resolve().parents[2] / "frontend" / "app.py"
    page = AppTest.from_file(str(entry)).run()
    page.switch_page("pages/d1_forecast.py").run()
    assert not page.exception
    assert calls == ["/health", "/forecast/health"]
    assert page.error[0].value == "Forecast unavailable (HTTP 503)."
