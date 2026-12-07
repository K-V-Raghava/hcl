"""Exercise the web entry point and load-report lifecycle using a local TestClient."""
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Open an offline test client with dashboard prewarming disabled.
    These file-serving tests need no connection to the demo database."""
    monkeypatch.setenv("WARM_CACHE", "false")
    with TestClient(main.app) as test_client:
        yield test_client


def test_ui_serves_app_root(client: TestClient) -> None:
    """Request the mounted directory as a browser would.
    Check that collection navigation, the image preload and sign-in dialog arrive as HTML."""
    response = client.get("/ui/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'id="app"' in response.text
    assert 'id="cover-title"' in response.text
    assert 'id="destinations"' in response.text
    assert '<dialog id="sign-in"' in response.text
    assert 'id="theme-toggle"' in response.text
    assert 'imagesrcset=' in response.text
    assert response.text.count('data-region="') == 8


def test_public_faq_serves_topics_and_answers(client: TestClient) -> None:
    """Check that visitors receive all three FAQ links, topic filters and sourced questions.
    The inert HTML keeps the accordions out of the landing page until the first visit."""
    page = client.get("/ui/").text
    assert page.count('href="#/faq" data-faq') == 3
    assert 'id="faq-title" tabindex="-1">Frequently asked questions</h1>' in page
    assert '<input type="search" id="faq-search"' in page
    assert 'data-signin data-concierge' in page
    template = page.split('<script type="text/html" id="faq-content">', 1)[1].split("</script>", 1)[0]
    for topic in (
        "Resort Tokens", "Bookings and cancellations", "Loyalty tiers", "Exchanges and partners",
        "Ownership", "Airport transfers", "About the concierge",
    ):
        assert f'aria-pressed="false">{topic}</button>' in page
        group = template.split(f"<section><h2>{topic}</h2>", 1)[1].split("</section>", 1)[0]
        assert 3 <= group.count("<details><summary>") <= 5
        assert group.count("<details>") == group.count("<small>Source: ")
    assert "Cancellation Policy v2.0 · Standard refund" in template
    assert "at least 14 days before your scheduled check-in" in template
    assert "at least 60 days before the start of your owned week" in template


@pytest.mark.parametrize(("asset", "mime"), [
    ("styles.css", "text/css"), ("app.js", "javascript"),
    ("assets/coast.svg", "image/svg+xml"), ("assets/mark.svg", "image/svg+xml"),
    ("assets/napali-768.webp", "image/webp"),
    ("assets/napali-1280.webp", "image/webp"), ("assets/napali-2400.webp", "image/webp"),
    ("assets/destinations.webp", "image/webp"), ("assets/instrument-serif-latin.woff2", "font/woff2"),
])
def test_ui_asset(client: TestClient, asset: str, mime: str) -> None:
    """Load each asset from the same directory referenced by the page.
    Check cache validators and gzip delivery for assets above the middleware threshold."""
    response = client.get(f"/ui/{asset}", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert mime in response.headers["content-type"]
    assert response.content
    assert response.headers["last-modified"]
    if len(response.content) >= 1024:
        assert response.headers["content-encoding"] == "gzip"
    cached = client.get(f"/ui/{asset}", headers={"If-None-Match": response.headers["etag"]})
    assert cached.status_code == 304


def test_missing_load_report(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the report route at a file that does not exist.
    An empty benchmark history must have a distinct, readable 404."""
    monkeypatch.setattr(main, "LOAD_REPORT_PATH", tmp_path / "missing.json")
    response = client.get("/perf/load-report")
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "No load report yet."


def test_saved_load_report(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a benchmark document written to the temporary directory.
    A populated level and a null field must survive the round trip unchanged."""
    path = tmp_path / "report.json"
    report = {"generated_at": "2026-12-07", "runs": [
        {"label": "Offline", "mode": "mock", "levels": [{"concurrency": 2, "expected_status_match": None}]}
    ]}
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(main, "LOAD_REPORT_PATH", path)
    response = client.get("/perf/load-report")
    assert response.status_code == 200
    assert response.json() == report


def test_recorded_frontend_budgets(client: TestClient) -> None:
    """Check the size budgets and the recorded audit for the shipped frontend assets.
    A changed bundle needs matching evidence before Ops can display its Lighthouse scores."""
    audit = client.get("/ui/assets/signin-audit.json").json()
    paths = {
        "html_bytes": "", "js_bytes": "app.js", "css_bytes": "styles.css",
        "font_bytes": "assets/instrument-serif-latin.woff2", "destinations_bytes": "assets/destinations.webp",
        "hero_768_bytes": "assets/napali-768.webp",
        "hero_1280_bytes": "assets/napali-1280.webp", "hero_2400_bytes": "assets/napali-2400.webp",
        "mark_bytes": "assets/mark.svg",
    }
    sizes = {key: len(client.get(f"/ui/{path}").content) for key, path in paths.items()}
    assert sizes == audit["asset_bytes"]
    assert sizes["js_bytes"] <= 100_000
    assert sizes["css_bytes"] <= 60_000
    assert sizes["font_bytes"] <= 70_000
    assert max(size for key, size in sizes.items() if key.startswith("hero_")) <= 250_000
    assert audit["version"] == "12.2.1"

    # The cold navigation selects exactly one responsive hero and reads the live directory.
    common = sum(size for key, size in sizes.items() if not key.startswith("hero_"))
    for entry in (audit, audit["signin"]):
        for profile, limit_ms in (("desktop", 1500), ("mobile", 2500)):
            result = entry[profile]
            assert result["raw_bytes"] == common + sizes[result["hero_key"]] + result["directory_bytes"]
            assert result["raw_bytes"] <= 900_000
            assert 0 < result["requests"] <= 10
            assert result["external_requests"] == 0
            assert result["longest_task_ms"] <= 50  # budget: no main-thread task over 50 ms (Lighthouse lists tasks >= 50 ms)
            assert 0 <= result["cls"] <= 0.05
            assert 0 < result["lcp_ms"] <= limit_ms
            assert 95 <= result["performance"] <= 100
            assert result["accessibility"] == 100
            assert 95 <= result["best-practices"] <= 100


def test_invalid_load_report(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                             caplog: pytest.LogCaptureFixture) -> None:
    """Serve a malformed report and verify the operator error and server log.
    A broken file must remain distinguishable from an absent first run."""
    path = tmp_path / "invalid.json"
    path.write_text('{"runs":', encoding="utf-8")
    monkeypatch.setattr(main, "LOAD_REPORT_PATH", path)
    with caplog.at_level(logging.ERROR, logger=main.__name__):
        response = client.get("/perf/load-report")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal"
    assert "could not be read" in response.json()["error"]["message"]
    assert "Could not read the load report" in caplog.text
