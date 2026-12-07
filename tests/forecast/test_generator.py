"""Check seeded synthetic demand, inventory admission and canonical resort identity."""
from datetime import date
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

from app.forecast import calibrate, data_synthetic, generate
from app.forecast.features import build_grid


def _sim(seed: int = 42, accepts_tokens: bool = True) -> pd.DataFrame:
    """Simulate a single Florida resort with a repeatable demand seed.
    The acceptance switch exercises the D2 token eligibility rule."""
    rng = np.random.default_rng(seed)
    r = generate.Resort("R-FL-01", "GRI Test", "Florida", "US", "beach", 60, 200.0, True, accepts_tokens)
    clo = pd.DataFrame(columns=["resort_id", "start_date", "end_date", "reason", "announced_at"])
    ev = pd.DataFrame(columns=["resort_id", "name", "start_date", "end_date"])
    return generate.simulate_resort(r, calibrate.DEFAULTS, rng, clo, ev, date(2024, 1, 1),
                                    date(2025, 6, 30), date(2025, 3, 1))


def test_generator_is_reproducible() -> None:
    """Generate the same resort twice with the same seed.
    Equality of all rows makes offline smoke tests repeatable."""
    a, b = _sim(), _sim()
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))


def test_generator_invariants() -> None:
    """Check date ordering, segment cash prices and capacity for a synthetic resort.
    These invariants keep later model targets physically meaningful."""
    df = _sim()
    clock = pd.Timestamp("2025-03-01")
    assert (df.created_at < clock).all(), "nothing booked after the clock"
    c = df[df.cancelled_at.notna()]
    assert (c.cancelled_at >= c.created_at).all() and (c.cancelled_at <= c.check_in).all()
    assert set(df.status) <= {"stayed", "cancelled", "confirmed"}
    assert (df.loc[df.status == "confirmed", "check_in"] >= clock).all()
    assert (df.loc[df.segment != "cash", "adr_usd"] == 0).all()
    b = df.rename(columns={"resort_id": "property_id", "adr_usd": "adr"})
    days = pd.date_range("2023-12-01", "2025-08-31")
    g = build_grid(b, "R-FL-01", 60, days, clock - pd.Timedelta(days=1))
    assert g.final.max() <= 60, "capacity is never exceeded"


def test_catalog_identity_and_geography_stay_together(tmp_path: Path) -> None:
    """Read an out-of-order catalog and attach D1 assumptions by region.
    This catches positional joins that assign tropical features to Colorado."""
    path = tmp_path / "catalog.db"
    rows = [("R-CO-01", "Aspen", "Colorado", "US", 0), ("R-HI-03", "GRI Lava Ridge", "Hawaii", "US", 1)]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE resorts(resort_id, name, region, country, accepts_tokens)")
        db.executemany("INSERT INTO resorts VALUES (?, ?, ?, ?, ?)", rows)
    before = path.read_bytes()
    catalog = data_synthetic.load_catalog(path)
    resorts = generate.build_resorts(np.random.default_rng(42), catalog)
    assert [(r.resort_id, r.name, r.region, r.climate) for r in resorts] == [
        ("R-HI-03", "GRI Lava Ridge", "Hawaii", "tropical"), ("R-CO-01", "Aspen", "Colorado", "ski")
    ]
    assert [r.accepts_tokens for r in resorts] == [True, False]
    assert path.read_bytes() == before


def test_cancellation_releases_inventory_on_the_day_it_occurs() -> None:
    """Try booking the same room before and after the first guest cancels.
    The simulator must reject the early competing booking even though a cancellation is pending."""
    bookings = pd.DataFrame({
        "booking_id": ["A", "B", "C"], "nights": [1, 1, 1],
        "created_at": pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-04"]),
        "check_in": pd.to_datetime(["2026-11-10"] * 3),
        "cancelled_at": pd.to_datetime(["2026-11-04", None, None]),
    })
    accepted = generate.admit_bookings(bookings, pd.Timestamp("2026-11-01"), 15, 1)
    assert list(accepted.booking_id) == ["A", "C"]

def test_nonparticipating_resort_has_no_token_stays() -> None:
    """Generate a synthetic resort where the D2 catalog disables token stays.
    Its revenue and occupancy must use only the other stay segments."""
    bookings = _sim(accepts_tokens=False)
    assert "token" not in set(bookings.segment)
