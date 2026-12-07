from datetime import date

import numpy as np
import pandas as pd

from app.forecast import calibrate, generate
from app.forecast.features import build_grid


def _sim(seed=42):
    rng = np.random.default_rng(seed)
    r = generate.Resort("R-T01", "GRI Test", "Florida", "US", "beach", 60, 200.0, True)
    clo = pd.DataFrame(columns=["resort_id", "start_date", "end_date", "reason", "announced_at"])
    ev = pd.DataFrame(columns=["resort_id", "name", "start_date", "end_date"])
    return generate.simulate_resort(r, calibrate.DEFAULTS, rng, clo, ev, date(2024, 1, 1),
                                    date(2025, 6, 30), date(2025, 3, 1))


def test_generator_is_reproducible():
    a, b = _sim(), _sim()
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))


def test_generator_invariants():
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
    g = build_grid(b, "R-T01", 60, days, clock - pd.Timedelta(days=1))
    assert g.final.max() <= 60, "capacity is never exceeded"
