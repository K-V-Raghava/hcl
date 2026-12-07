"""Offline reader for the archived hotel benchmark and its synthetic test fixtures.
The GRI training and serving paths use the synthetic resort catalog."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from .config import load_config, paths
from .quality import QualityReport

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], start=1)}


def load_raw(path: Path | None = None) -> pd.DataFrame:
    """Read a local CSV for historical analysis.
    Missing inputs raise FileNotFoundError without making a network request."""
    return pd.read_csv(path or paths().public_csv)


def clean(raw: pd.DataFrame, capacity_cutoff: pd.Timestamp = pd.Timestamp("2016-06-30")
          ) -> tuple[pd.DataFrame, pd.DataFrame, QualityReport]:
    """Normalize historical-format records and report input defects.
    Estimate hotel capacity only from stays completed by the pre-training cutoff."""
    cfg = load_config()["public"]
    rep = QualityReport(dataset="hotel_booking_demand", rows_in=len(raw))
    df = raw.copy()

    # Missing values: only `children`, `country`, `agent`, `company` have gaps; none is a model
    # input, so they are recorded and left alone. This is a deliberate, explicit decision.
    for col, n in df.isna().sum().items():
        if n:
            rep.add(f"missing_{col}", int(n), "kept: column not used by the forecast")

    df["check_in"] = pd.to_datetime(dict(
        year=df["arrival_date_year"], month=df["arrival_date_month"].map(MONTHS),
        day=df["arrival_date_day_of_month"]))
    df["nights"] = (df["stays_in_weekend_nights"] + df["stays_in_week_nights"]).astype(int)
    df["created_at"] = df["check_in"] - pd.to_timedelta(df["lead_time"], unit="D")

    # Identical rows: the dataset has no booking id, and identical rows are usually rooms of one
    # group booking. Dropping them would erase real room-nights, so we keep them.
    dup = int(df.duplicated().sum())
    rep.add("identical_rows", dup, "kept: no booking id; treated as separate rooms of a group")

    zero = df["nights"] <= 0
    rep.add("zero_night_stays", int(zero.sum()), "dropped: consume no room-night")
    df = df[~zero]

    neg = df["adr"] < 0
    rep.add("negative_adr", int(neg.sum()), "set to missing, then imputed")
    df.loc[neg, "adr"] = np.nan
    high = df["adr"] > cfg["adr_cap"]
    rep.add("adr_above_cap", int(high.sum()), f"> {cfg['adr_cap']}: set to missing, then imputed")
    df.loc[high, "adr"] = np.nan
    zero_adr = (df["adr"] == 0).sum()
    rep.add("zero_adr", int(zero_adr), "kept: complimentary or package stays bring no room revenue")
    # A fixed fallback is observable before any booking in the sample.
    n_imp = int(df["adr"].isna().sum())
    df["adr"] = df["adr"].fillna(cfg["fallback_adr"])
    rep.add("adr_imputed", n_imp, "fixed benchmark tariff in source currency")

    cancelled = df["is_canceled"] == 1
    df["status"] = np.where(cancelled, "cancelled", "stayed")
    df["cancelled_at"] = pd.to_datetime(df["reservation_status_date"]).where(cancelled)
    # A no-show is recorded on the arrival date: the room was held until then.
    early = cancelled & (df["cancelled_at"] < df["created_at"])
    rep.add("cancel_before_create", int(early.sum()), "clamped to booking date")
    df.loc[early, "cancelled_at"] = df.loc[early, "created_at"]
    late = cancelled & (df["cancelled_at"] > df["check_in"])
    rep.add("cancel_after_checkin", int(late.sum()), "clamped to check-in date")
    df.loc[late, "cancelled_at"] = df.loc[late, "check_in"]

    seg = df["market_segment"].str.lower()
    df["segment"] = np.select([seg.eq("complementary"), seg.str.contains("group")],
                              ["comp", "group"], "cash")
    df["property_id"] = df["hotel"].map({"Resort Hotel": "PUB-RESORT", "City Hotel": "PUB-CITY"})

    bookings = pd.DataFrame({
        "booking_id": [f"HBD-{i:06d}" for i in range(len(df))],
        "property_id": df["property_id"].to_numpy(),
        "created_at": df["created_at"].dt.normalize().to_numpy(),
        "check_in": df["check_in"].to_numpy(),
        "nights": df["nights"].to_numpy(),
        "status": df["status"].to_numpy(),
        "cancelled_at": df["cancelled_at"].dt.normalize().to_numpy(),
        "segment": df["segment"].to_numpy(),
        "adr": df["adr"].astype(float).to_numpy(),
        "lead_time": df["lead_time"].to_numpy(),
    })

    # Capacity is not in the dataset: infer it from the busiest nights (assumption, labelled).
    props = []
    checkout = bookings.check_in + pd.to_timedelta(bookings.nights, unit="D")
    completed = bookings[(bookings.status == "stayed") & (checkout <= capacity_cutoff)]
    if set(completed.property_id) != set(bookings.property_id):
        raise ValueError("A hotel has no completed stays by the capacity calibration cutoff.")
    for pid, g in completed.groupby("property_id"):
        occ = nightly_counts(g)
        units = int(np.ceil(occ.quantile(cfg["capacity_quantile"])))
        props.append({"property_id": pid,
                      "name": "Resort Hotel (Algarve)" if pid == "PUB-RESORT" else "City Hotel (Lisbon)",
                      "region": "Europe", "climate": "beach" if pid == "PUB-RESORT" else "city",
                      "country": "PT", "units": units, "source": "public"})
        rep.add(f"capacity_inferred_{pid}", units,
                f"p{int(cfg['capacity_quantile'] * 100)} of nightly occupied rooms (assumption)")
    properties = pd.DataFrame(props)

    # Coverage check: early City Hotel months are thinner than later years. We flag rather than
    # drop; the backtest only uses origins with a full year of history behind them.
    monthly = bookings[bookings.status == "stayed"].groupby(
        ["property_id", bookings["check_in"].dt.to_period("M")]).size()
    rep.add("months_covered", int(monthly.index.get_level_values(1).nunique()),
            "arrival months in the file")
    rep.rows_out = len(bookings)
    return bookings, properties, rep


def nightly_counts(b: pd.DataFrame) -> pd.Series:
    """Count occupied rooms for each night in a set of completed stays.
    A checkout-exclusive difference array accumulates one room per booking."""
    start = b["check_in"].min()
    end = (b["check_in"] + pd.to_timedelta(b["nights"], unit="D")).max()
    idx = pd.date_range(start, end, freq="D")
    diff = np.zeros(len(idx) + 1, dtype=np.int64)
    s = ((b["check_in"] - start).dt.days).to_numpy()
    e = s + b["nights"].to_numpy()
    np.add.at(diff, s, 1)
    np.add.at(diff, np.minimum(e, len(idx)), -1)
    return pd.Series(np.cumsum(diff[:-1]), index=idx)
