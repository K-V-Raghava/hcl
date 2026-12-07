"""Load and clean the synthetic GRI booking history from gri.db (raw -> standard frame)."""
from __future__ import annotations

import sqlite3

import numpy as np
import pandas as pd

from .quality import QualityReport


def load_raw(conn: sqlite3.Connection) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    b = pd.read_sql("SELECT * FROM stay_bookings", conn)
    inv = pd.read_sql("SELECT * FROM resort_inventory", conn)
    clo = pd.read_sql("SELECT * FROM resort_closures", conn)
    ev = pd.read_sql("SELECT * FROM resort_events", conn)
    return b, inv, clo, ev


def clean(raw: pd.DataFrame) -> tuple[pd.DataFrame, QualityReport]:
    rep = QualityReport(dataset="gri_synthetic.stay_bookings", rows_in=len(raw))
    df = raw.copy()
    for c in ("created_at", "check_in", "cancelled_at"):
        df[c] = pd.to_datetime(df[c])

    dup = df.duplicated(subset=["booking_id"], keep="first")
    rep.add("duplicate_booking_id", int(dup.sum()), "dropped: keep first copy")
    df = df[~dup]

    zero = df["nights"] <= 0
    rep.add("zero_or_negative_nights", int(zero.sum()), "dropped: consume no room-night")
    df = df[~zero]

    late = df["created_at"] > df["check_in"]
    rep.add("created_after_checkin", int(late.sum()), "booking date set to check-in (walk-in)")
    df.loc[late, "created_at"] = df.loc[late, "check_in"]

    bad_cancel = df["cancelled_at"].notna() & (df["cancelled_at"] < df["created_at"])
    rep.add("cancel_before_create", int(bad_cancel.sum()), "clamped to booking date")
    df.loc[bad_cancel, "cancelled_at"] = df.loc[bad_cancel, "created_at"]

    status_gap = (df["status"] == "cancelled") & df["cancelled_at"].isna()
    rep.add("cancelled_without_date", int(status_gap.sum()), "cancel date set to check-in")
    df.loc[status_gap, "cancelled_at"] = df.loc[status_gap, "check_in"]

    cash = df["segment"] == "cash"
    bad_adr = cash & ((df["adr_usd"] <= 0) | (df["adr_usd"] > 5000))
    rep.add("cash_adr_out_of_range", int(bad_adr.sum()), "set to missing, then imputed")
    df.loc[bad_adr, "adr_usd"] = np.nan
    miss = cash & df["adr_usd"].isna()
    rep.add("cash_adr_missing", int(miss.sum()), "imputed: median ADR for resort and month")
    med = df[cash].groupby([df["resort_id"], df["check_in"].dt.to_period("M")])["adr_usd"].transform("median")
    df.loc[miss, "adr_usd"] = med.reindex(df.index)[miss]
    df["adr_usd"] = df["adr_usd"].fillna(0.0)
    non_cash_rev = (~cash) & (df["adr_usd"] > 0)
    rep.add("non_cash_with_price", int(non_cash_rev.sum()), "set to 0: owner/token stays bring no cash")
    df.loc[non_cash_rev, "adr_usd"] = 0.0

    out = pd.DataFrame({
        "booking_id": df["booking_id"], "property_id": df["resort_id"],
        "created_at": df["created_at"].dt.normalize(), "check_in": df["check_in"].dt.normalize(),
        "nights": df["nights"].astype(int), "status": df["status"],
        "cancelled_at": df["cancelled_at"].dt.normalize(), "segment": df["segment"],
        "adr": df["adr_usd"].astype(float),
        "lead_time": (df["check_in"] - df["created_at"]).dt.days,
    }).reset_index(drop=True)
    rep.rows_out = len(out)
    return out, rep


def properties_from_inventory(inv: pd.DataFrame) -> pd.DataFrame:
    p = inv.rename(columns={"resort_id": "property_id"}).copy()
    p["source"] = "synthetic"
    return p
