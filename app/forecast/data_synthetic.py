"""Read the canonical resort catalog and clean simulated booking records for D1."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from app.db import connect

from .quality import QualityReport


def load_catalog(db_path: Path, limit: int | None = None) -> pd.DataFrame:
    """Read resort identities and geography from the platform catalog.
    Put the three fixed Hawaii resorts first so a small smoke run exercises the demo."""
    query = """SELECT resort_id, name, region, country, accepts_tokens FROM resorts
               ORDER BY CASE WHEN region = 'Hawaii' THEN 0 ELSE 1 END, resort_id LIMIT ?"""
    with closing(connect(db_path, readonly=True)) as conn:
        catalog = pd.read_sql_query(query, conn, params=(limit if limit is not None else -1,))
    if catalog.empty:
        raise ValueError("The D2 resort catalog is empty. Run the synthetic data generator first.")
    return catalog


def clean(raw: pd.DataFrame, base_rates: pd.Series | None = None) -> tuple[pd.DataFrame, QualityReport]:
    """Validate synthetic booking dates, room nights and cash rates.
    Missing rates use the simulation's published base tariff available at booking time."""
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
    rep.add("created_after_checkin", int(late.sum()), "excluded: original booking date is unknown")
    df = df.loc[~late].copy()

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
    rep.add("cash_adr_missing", int(miss.sum()), "imputed: resort base tariff, fallback USD 200")
    tariff = df.loc[miss, "resort_id"].map(base_rates if base_rates is not None else {})
    df.loc[miss, "adr_usd"] = tariff.fillna(200.0)
    non_cash_rev = (~cash) & (df["adr_usd"] > 0)
    rep.add("non_cash_with_price", int(non_cash_rev.sum()), "set to 0: owner/token stays bring no cash")
    df.loc[~cash, "adr_usd"] = 0.0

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
    """Expose simulator inventory through the common feature-table columns.
    The property_id column carries the original D2 resort ID."""
    p = inv.rename(columns={"resort_id": "property_id"}).copy()
    p["source"] = "synthetic"
    return p
