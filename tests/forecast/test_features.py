import numpy as np
import pandas as pd

from app.forecast.features import FEATURES_FULL, build_features, build_grid


def _one(created, check_in, nights, cancelled=None):
    return pd.DataFrame([{
        "property_id": "P1", "created_at": pd.Timestamp(created), "check_in": pd.Timestamp(check_in),
        "nights": nights, "cancelled_at": pd.Timestamp(cancelled) if cancelled else pd.NaT,
        "adr": 100.0}])


DAYS = pd.date_range("2024-01-01", "2024-01-20")


def test_on_the_books_counts_a_booking_from_its_creation_date():
    g = build_grid(_one("2024-01-02", "2024-01-06", 2), "P1", 10, DAYS, pd.Timestamp("2024-01-20"))
    i = lambda s: DAYS.get_loc(pd.Timestamp(s))  # noqa: E731
    assert g.otb[i("2024-01-01"), i("2024-01-06")] == 0      # not yet booked
    assert g.otb[i("2024-01-02"), i("2024-01-06")] == 1      # booked that day
    assert g.otb[i("2024-01-02"), i("2024-01-07")] == 1      # second night
    assert g.otb[i("2024-01-02"), i("2024-01-08")] == 0      # checked out
    assert g.final[i("2024-01-06")] == 1 and g.final[i("2024-01-08")] == 0
    assert g.otb_rev[i("2024-01-03"), i("2024-01-06")] == 100


def test_cancelled_booking_leaves_the_books_on_its_cancel_date():
    g = build_grid(_one("2024-01-02", "2024-01-10", 1, "2024-01-05"), "P1", 10, DAYS,
                   pd.Timestamp("2024-01-20"))
    i = lambda s: DAYS.get_loc(pd.Timestamp(s))  # noqa: E731
    assert g.otb[i("2024-01-04"), i("2024-01-10")] == 1
    assert g.otb[i("2024-01-05"), i("2024-01-10")] == 0
    assert g.final[i("2024-01-10")] == 0


def test_feature_table_has_one_row_per_origin_and_horizon(toy_bookings):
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
