"""Define simulator assumptions and helpers for historical calibration experiments.
The synthetic pipeline uses the fixed distributions below."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

LEAD_BINS = [0, 8, 31, 91, 181, 366, 10_000]

DEFAULTS = {
    "source": "defaults measured from Hotel Booking Demand (Resort Hotel), 2026-12-07",
    # lead-time quantiles at 0, 5, ..., 100 %
    "lead_quantiles": [0, 0, 1, 3, 7, 12, 18, 26, 35, 45, 57, 70, 85, 101, 118, 139, 160, 186,
                       216, 262, 737],
    "los_pmf": {"1": 0.19, "2": 0.17, "3": 0.14, "4": 0.12, "5": 0.08, "6": 0.05, "7": 0.13,
                "8": 0.02, "9": 0.02, "10": 0.03, "11": 0.01, "12": 0.01, "13": 0.01, "14": 0.02},
    "cancel_by_lead_bin": [0.07, 0.22, 0.32, 0.37, 0.41, 0.47],
    "dow_profile": [0.98, 0.99, 1.0, 1.0, 1.02, 1.07, 0.94],
}


def calibrate(bookings: pd.DataFrame, property_id: str = "PUB-RESORT") -> dict:
    """Estimate lead times, stay lengths and cancel rates for one historical-format property.
    These distributions can be compared with the fixed simulator assumptions."""
    b = bookings[(bookings.property_id == property_id) & (bookings.segment == "cash")]
    lead = b["lead_time"].to_numpy()
    q = np.quantile(lead, np.linspace(0, 1, 21)).round(0).astype(int).tolist()
    los = b.loc[b.nights.between(1, 14), "nights"].value_counts(normalize=True).sort_index()
    bins = pd.cut(b["lead_time"], LEAD_BINS, right=False)
    canc = b.assign(c=b.status.eq("cancelled")).groupby(bins, observed=False)["c"].mean()
    stayed = b[b.status == "stayed"]
    from .data_public import nightly_counts
    occ = nightly_counts(stayed)
    dow = occ.groupby(occ.index.dayofweek).mean()
    return {
        "source": f"measured on cleaned Hotel Booking Demand, {property_id}, cash segment",
        "lead_quantiles": q,
        "los_pmf": {str(int(k)): round(float(v), 4) for k, v in los.items()},
        "cancel_by_lead_bin": [round(float(x), 4) for x in canc.fillna(0.3).tolist()],
        "dow_profile": [round(float(x), 4) for x in (dow / dow.mean()).tolist()],
    }


def load_or_default(path: Path) -> dict:
    """Read a calibration summary when available.
    A missing local file uses the frozen simulator assumptions."""
    if path.exists():
        return json.loads(path.read_text())
    log.warning("calibration file missing; using documented defaults")
    return DEFAULTS


def sample_lead(rng: np.random.Generator, quantiles: list[int], n: int) -> np.ndarray:
    """Draw synthetic lead times by interpolating the supplied quantiles.
    The caller owns the seeded random generator for reproducibility."""
    u = rng.random(n)
    grid = np.linspace(0, 1, len(quantiles))
    return np.interp(u, grid, quantiles).round().astype(int)
