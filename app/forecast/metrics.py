"""Forecast error metrics. Occupancy errors are weighted in room-nights so big resorts count more."""
from __future__ import annotations

import numpy as np
import pandas as pd


def wape(y: np.ndarray, f: np.ndarray) -> float:
    """Return total absolute error divided by total absolute demand.
    A zero denominator yields an undefined metric."""
    d = np.abs(y).sum()
    return float(np.abs(y - f).sum() / d) if d > 0 else float("nan")


def mae(y: np.ndarray, f: np.ndarray) -> float:
    """Return mean absolute error in the original measurement units.
    This describes typical point error for each model and horizon."""
    return float(np.mean(np.abs(y - f)))


def rmse(y: np.ndarray, f: np.ndarray) -> float:
    """Return the root mean squared error in the original units.
    Squaring emphasizes unusually large forecast misses."""
    return float(np.sqrt(np.mean((y - f) ** 2)))


def mape(y: np.ndarray, f: np.ndarray, floor: float = 0.05) -> float:
    """Return mean absolute percentage error over actuals above the configured floor.
    Very small or zero occupancy would otherwise dominate or divide by zero."""
    m = np.abs(y) > floor
    return float(np.mean(np.abs((y[m] - f[m]) / y[m]))) if m.any() else float("nan")


def bias(y: np.ndarray, f: np.ndarray) -> float:
    """Compute signed total error relative to total absolute demand.
    The gate uses this measure to detect systematic over- or underforecasting."""
    d = np.abs(y).sum()
    return float((f - y).sum() / d) if d > 0 else float("nan")


def band_of(h: pd.Series, bands: list[list[int]]) -> pd.Series:
    """Map each forecast horizon to its configured inclusive day range.
    Shared band labels align scoring, uncertainty and reporting."""
    labels = [f"{a}-{b}" for a, b in bands]
    out = pd.Series(index=h.index, dtype=object)
    for (a, b), lab in zip(bands, labels):
        out[(h >= a) & (h <= b)] = lab
    return out


def score(df: pd.DataFrame, models: list[str], bands: list[list[int]], target: str = "y_occ",
          weight: str = "units") -> pd.DataFrame:
    """Metrics per model and horizon band (+ 'all'). Occupancy is scored in room-nights for WAPE
    and bias, and in occupancy points (0-1) for MAE, RMSE and MAPE."""
    rows = []
    df = df.assign(band=band_of(df["h"], bands))
    groups = [("all", df)] + [(b, g) for b, g in df.groupby("band", sort=False)]
    for band, g in groups:
        y = g[target].to_numpy()
        w = g[weight].to_numpy()
        for m in models:
            f = g[m].to_numpy()
            rows.append({"model": m, "band": band, "n": len(g),
                         "wape": wape(y * w, f * w), "mae": mae(y, f), "rmse": rmse(y, f),
                         "mape": mape(y, f), "bias": bias(y * w, f * w)})
    return pd.DataFrame(rows)
