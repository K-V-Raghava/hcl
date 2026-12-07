"""Forecast error metrics. Occupancy errors are weighted in room-nights so big resorts count more."""
from __future__ import annotations

import numpy as np
import pandas as pd


def wape(y: np.ndarray, f: np.ndarray) -> float:
    d = np.abs(y).sum()
    return float(np.abs(y - f).sum() / d) if d > 0 else float("nan")


def mae(y, f) -> float:
    return float(np.mean(np.abs(y - f)))


def rmse(y, f) -> float:
    return float(np.sqrt(np.mean((y - f) ** 2)))


def mape(y, f, floor: float = 0.05) -> float:
    """MAPE only on days with occupancy above `floor`; near-zero actuals make it explode."""
    m = np.abs(y) > floor
    return float(np.mean(np.abs((y[m] - f[m]) / y[m]))) if m.any() else float("nan")


def bias(y, f) -> float:
    d = np.abs(y).sum()
    return float((f - y).sum() / d) if d > 0 else float("nan")


def band_of(h: pd.Series, bands: list[list[int]]) -> pd.Series:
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
