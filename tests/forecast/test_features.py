"""Check booking, cancellation and stay boundaries on small synthetic property grids."""
import numpy as np
import pandas as pd

from app.forecast.features import FEATURES_FULL, build_features, build_grid


def _one(created: str, check_in: str, nights: int, cancelled: str | None = None) -> pd.DataFrame:
    """Create a single synthetic booking with optional cancellation.
    Grid tests use it to inspect the exact days a room occupies inventory."""
    return pd.DataFrame([{
        "property_id": "P1", "created_at": pd.Timestamp(created), "check_in": pd.Timestamp(check_in),
        "nights": nights, "cancelled_at": pd.Timestamp(cancelled) if cancelled else pd.NaT,
        "adr": 100.0}])


DAYS = pd.date_range("2024-01-01", "2024-01-20")


def test_on_the_books_counts_a_booking_from_its_creation_date() -> None:
    """Check when a booking first appears on the books and when it checks out.
    Room counts and cash revenue include only its occupied nights."""
    g = build_grid(_one("2024-01-02", "2024-01-06", 2), "P1", 10, DAYS, pd.Timestamp("2024-01-20"))
    assert g.otb[DAYS.get_loc("2024-01-01"), DAYS.get_loc("2024-01-06")] == 0      # not yet booked
    assert g.otb[DAYS.get_loc("2024-01-02"), DAYS.get_loc("2024-01-06")] == 1      # booked that day
    assert g.otb[DAYS.get_loc("2024-01-02"), DAYS.get_loc("2024-01-07")] == 1      # second night
    assert g.otb[DAYS.get_loc("2024-01-02"), DAYS.get_loc("2024-01-08")] == 0      # checked out
    assert g.final[DAYS.get_loc("2024-01-06")] == 1 and g.final[DAYS.get_loc("2024-01-08")] == 0
    assert g.otb_rev[DAYS.get_loc("2024-01-03"), DAYS.get_loc("2024-01-06")] == 100


def test_cancelled_booking_leaves_the_books_on_its_cancel_date() -> None:
    """Check inventory on both sides of a cancellation date.
    A canceled stay occupies no room at check-in."""
    g = build_grid(_one("2024-01-02", "2024-01-10", 1, "2024-01-05"), "P1", 10, DAYS,
                   pd.Timestamp("2024-01-20"))
    assert g.otb[DAYS.get_loc("2024-01-04"), DAYS.get_loc("2024-01-10")] == 1
    assert g.otb[DAYS.get_loc("2024-01-05"), DAYS.get_loc("2024-01-10")] == 0
    assert g.final[DAYS.get_loc("2024-01-10")] == 0


def test_feature_table_has_one_row_per_origin_and_horizon(toy_bookings: tuple[pd.DataFrame, pd.DataFrame]) -> None:
    """Check row coverage and the relation between horizon, origin and stay date.
    Labels remain missing for stays beyond the last observed day."""
    b, props = toy_bookings
    f, _, _ = build_features(b, props, pd.Timestamp("2021-12-01"), pd.Timestamp("2024-03-31"),
                             pd.Timestamp("2023-12-31"), 90, 7, pd.Timestamp("2023-02-15"))
    assert set(FEATURES_FULL) <= set(f.columns)
    assert f.groupby("origin").h.nunique().eq(90).all()
    assert (f.stay_date - f.origin).dt.days.eq(f.h).all()
    known = f[f.stay_date <= pd.Timestamp("2023-12-31")]
    assert known.y_occ.between(0, 1).all()
    assert f[f.stay_date > pd.Timestamp("2023-12-31")].y_occ.isna().all()
    assert np.isfinite(f.otb_occ).all()
