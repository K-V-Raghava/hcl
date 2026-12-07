"""Check point-in-time features and ensure selection labels are observable before holdout."""
import numpy as np
import pandas as pd
import pytest

from app.forecast.features import FEATURES_FULL, build_features

ORIGIN = pd.Timestamp("2023-06-30")


def _features(b: pd.DataFrame, props: pd.DataFrame) -> pd.DataFrame:
    """Build the feature slice at the fixed test origin.
    Sorting by stay date allows comparisons after the input bookings change."""
    f, _, _ = build_features(b, props, pd.Timestamp("2021-12-01"), pd.Timestamp("2024-03-31"),
                             pd.Timestamp("2023-12-31"), 90, 7, pd.Timestamp("2023-02-15"),
                             extra_origins=[ORIGIN])
    return f[f.origin == ORIGIN].set_index("stay_date")[FEATURES_FULL].sort_index()


def test_future_bookings_do_not_change_features_at_origin(toy_bookings: tuple[pd.DataFrame, pd.DataFrame]) -> None:
    """Append future bookings and later cancellation notices to the same history.
    Every feature at the original forecast origin must remain unchanged."""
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


def test_closure_enters_features_only_on_announcement(
    toy_bookings: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    """Check both sides of the announcement for the same future storm date.
    Forecasts made the day before must see normal inventory at that date."""
    bookings, props = toy_bookings
    announcement = ORIGIN + pd.Timedelta(days=1)
    stay = ORIGIN + pd.Timedelta(days=5)
    closures = pd.DataFrame([{"resort_id": "P1", "start_date": stay, "end_date": stay,
                              "announced_at": announcement}])
    rows, _, _ = build_features(bookings, props, pd.Timestamp("2021-12-01"), stay,
                                announcement, 7, 1, ORIGIN, closures=closures)
    closed = rows.loc[rows.stay_date == stay].set_index("origin").closed
    assert closed[ORIGIN] == 0
    assert closed[announcement] == 1


def test_future_rates_cannot_change_an_existing_bookings_cash_value() -> None:
    """Append a later booking for the same arrival month with a different rate.
    Cleaning must preserve the cash value visible at the earlier forecast origin."""
    from app.forecast.data_synthetic import clean

    raw = pd.DataFrame([{"booking_id": "A", "resort_id": "R-HI-01", "segment": "cash",
                         "created_at": "2026-10-01", "check_in": "2026-11-01", "nights": 1,
                         "status": "stayed", "cancelled_at": None, "adr_usd": np.nan}])
    later = raw.assign(booking_id="B", created_at="2026-10-28", adr_usd=900.0)
    original, _ = clean(raw)
    revised, _ = clean(pd.concat([raw, later], ignore_index=True))
    assert revised.loc[0, "adr"] == original.loc[0, "adr"]


def test_selection_stays_are_known_at_first_holdout_origin() -> None:
    """Check the last selection outcome is observable before scoring begins.
    Ninety-day forecasts from origins four weeks apart otherwise share future labels."""
    from app.forecast.backtest import backtest_origins

    for count in (4, 12):
        origins = backtest_origins(pd.Timestamp("2026-11-30"), 90, count, 28)
        first_holdout = count // 2
        assert origins[first_holdout - 1] + pd.Timedelta(days=90) <= origins[first_holdout]


def test_historical_format_cleaning_ignores_future_rates_and_stays() -> None:
    """Append high-price, high-occupancy fake records after the benchmark cutoff.
    Neither their rates nor occupied rooms may change the earlier booking or capacity."""
    from app.forecast.data_public import clean

    early = pd.DataFrame([{
        "hotel": "City Hotel", "arrival_date_year": 2016, "arrival_date_month": "June",
        "arrival_date_day_of_month": 1, "stays_in_weekend_nights": 0, "stays_in_week_nights": 2,
        "lead_time": 2, "adr": np.nan, "is_canceled": 0, "reservation_status_date": "2016-06-03",
        "market_segment": "Direct",
    }])
    later = pd.concat([early.assign(arrival_date_day_of_month=20, adr=900.0)] * 50, ignore_index=True)
    cutoff = pd.Timestamp("2016-06-10")
    first, capacity, _ = clean(early, cutoff)
    combined, updated, _ = clean(pd.concat([early, later], ignore_index=True), cutoff)
    assert combined.adr.iloc[0] == first.adr.iloc[0]
    assert updated.units.tolist() == capacity.units.tolist() == [1]


def test_tuning_outcomes_precede_first_selection_origin() -> None:
    """Check that even the longest horizon used to tune the residual model is known.
    Recomputing the dates from the platform clock prevents the windows from drifting apart."""
    from app.forecast.backtest import backtest_origins
    from app.forecast.tune import validation_origins

    last_day = pd.Timestamp("2026-11-30")
    selection_start = backtest_origins(last_day, 90, 12, 28)[0]
    assert max(validation_origins(last_day)) + pd.Timedelta(days=90) <= selection_start


def test_holdout_winner_cannot_choose_the_champion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make pickup perfect on selection dates and deliberately worse on holdout dates.
    The reported holdout loss must reflect the method chosen before scoring."""
    from app.forecast import backtest, pipeline

    last_known = pd.Timestamp("2026-11-30")
    origins = backtest.backtest_origins(last_known, 90, 4, 28)
    rows = []
    for i, origin in enumerate(origins):
        for h in range(1, 91):
            row = {"property_id": "R-HI-01", "units": 50, "origin": origin, "h": h, "closed": 0,
                   "stay_date": origin + pd.Timedelta(days=h), "y_occ": 0.5, "y_rev": 50.0,
                   "rev_lgbm_full": 50.0, "rev_seasonal_naive": 40.0}
            row.update({model: 0.4 for model in backtest.OCC_MODELS})
            row["pickup"] = 0.5 if i < 2 else 0.3
            row["lgbm_full"] = 0.4 if i < 2 else 0.5
            rows.append(row)
    predictions = pd.DataFrame(rows)
    monkeypatch.setattr(pipeline, "build_features", lambda *args, **kwargs: (pd.DataFrame(), {}, {}))
    monkeypatch.setattr(backtest, "run", lambda *args, **kwargs: predictions)
    empty = pd.DataFrame()
    track = pipeline.run_track("synthetic", empty, empty, origins[0], last_known, last_known,
                               4, 28, origins[0], 7, empty, empty)
    assert track["method"] == "pickup"
    aggregate = track["summary"]["occupancy"].query("band == 'all'").set_index("model")
    assert aggregate.loc["lgbm_full", "wape"] == 0.0
    assert np.isclose(aggregate.loc["pickup", "wape"], 0.4)
