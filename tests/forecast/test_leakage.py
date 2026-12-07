"""Leakage guard: information dated after a forecast origin must not change that origin's features.

We add bookings that are created *after* an origin (and cancel some existing ones later) and
check every feature at that origin is unchanged. If someone adds a feature that peeks at the
future, this test fails.
"""
import numpy as np
import pandas as pd

from app.forecast.features import FEATURES_FULL, build_features

ORIGIN = pd.Timestamp("2023-06-30")


def _features(b, props):
    f, _, _ = build_features(b, props, pd.Timestamp("2021-12-01"), pd.Timestamp("2024-03-31"),
                             pd.Timestamp("2023-12-31"), 90, 7, pd.Timestamp("2023-02-15"),
                             extra_origins=[ORIGIN])
    return f[f.origin == ORIGIN].set_index("stay_date")[FEATURES_FULL].sort_index()


def test_future_bookings_do_not_change_features_at_origin(toy_bookings):
    b, props = toy_bookings
    before = _features(b, props)

    rng = np.random.default_rng(1)
    future = b.sample(500, random_state=1).copy()
    future["created_at"] = ORIGIN + pd.to_timedelta(rng.integers(1, 30, len(future)), unit="D")
    future["check_in"] = future["created_at"] + pd.to_timedelta(rng.integers(1, 60, len(future)), unit="D")
    future["cancelled_at"] = pd.NaT
    future["booking_id"] = "F" + future["booking_id"]
    later_cancel = b.copy()
    mask = (later_cancel.created_at <= ORIGIN) & later_cancel.cancelled_at.isna() & (
        later_cancel.check_in > ORIGIN + pd.Timedelta(days=10))
    later_cancel.loc[mask, "cancelled_at"] = ORIGIN + pd.Timedelta(days=5)
    after = _features(pd.concat([later_cancel, future], ignore_index=True), props)

    # Last-year and recent-history features must be identical; everything else too.
    pd.testing.assert_frame_equal(before, after, check_exact=False, rtol=1e-6)
