"""Track A: the public Hotel Booking Demand dataset (Antonio, Almeida & Nunes, 2019; CC BY 4.0).

Real bookings for two Portuguese hotels, arrivals July 2015 to August 2017. We use it to:
  * calibrate lead-time, length-of-stay and cancellation behaviour for the synthetic GRI data;
  * measure forecasting accuracy on *real* demand, so accuracy claims are not an artefact of
    our own simulator.

Nothing from the file is committed to the repo; `fetch_public_data()` downloads it.
"""
from __future__ import annotations

import logging
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

from .config import load_config, paths
from .quality import QualityReport

log = logging.getLogger(__name__)

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], start=1)}


def fetch_public_data(dest: Path | None = None) -> Path:
    """Download the CSV if it is not present. Returns the local path."""
    cfg = load_config()["public"]
    dest = dest or paths().public_csv
    if dest.exists() and dest.stat().st_size > 1_000_000:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    log.info("downloading %s", cfg["url"])
    urllib.request.urlretrieve(cfg["url"], dest)  # noqa: S310 - fixed, documented URL
    return dest


def load_raw(path: Path | None = None) -> pd.DataFrame:
    return pd.read_csv(path or fetch_public_data())


def clean(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, QualityReport]:
    """Turn raw rows into the standard booking frame used by every D1 step.

    Returns (bookings, properties, report). Each rule records how many rows it touched.
    """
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
    # Impute ADR with the median for the same hotel and arrival month.
    key = [df["hotel"], df["check_in"].dt.to_period("M")]
    med = df.groupby(key)["adr"].transform("median")
    n_imp = int(df["adr"].isna().sum())
    df["adr"] = df["adr"].fillna(med).fillna(df["adr"].median())
    rep.add("adr_imputed", n_imp, "median ADR of same hotel and month")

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
    for pid, g in bookings[bookings["status"] == "stayed"].groupby("property_id"):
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
    """Occupied rooms per night from stayed bookings (one room per booking)."""
    start = b["check_in"].min()
    end = (b["check_in"] + pd.to_timedelta(b["nights"], unit="D")).max()
    idx = pd.date_range(start, end, freq="D")
    diff = np.zeros(len(idx) + 1, dtype=np.int64)
    s = ((b["check_in"] - start).dt.days).to_numpy()
    e = s + b["nights"].to_numpy()
    np.add.at(diff, s, 1)
    np.add.at(diff, np.minimum(e, len(idx)), -1)
    return pd.Series(np.cumsum(diff[:-1]), index=idx)
