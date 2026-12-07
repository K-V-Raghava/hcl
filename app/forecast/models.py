"""Forecasting approaches compared in the backtest.

1. seasonal_naive  - same weekday last year (the bar every model must beat)
2. pickup          - rooms on the books + average late pickup for that horizon and weekday
                     (classic hotel revenue-management method)
3. sarimax         - dynamic regression per resort: Fourier yearly terms, weekday and holiday
                     dummies, ARMA(1,1) errors (statistical benchmark)
4. lgbm_no_otb     - one global LightGBM over all resorts, calendar + last-year features only
5. lgbm_full       - the same plus on-the-books / pickup features
6. lgbm_residual   - pickup forecast + LightGBM trained on pickup's error (stacking on a strong
                     domain baseline: the model only learns corrections)
7. ensemble        - mean of lgbm_full and pickup
All forecasts are clipped to [0, 1] occupancy and to 0 on announced closures.
"""
from __future__ import annotations

import logging
import warnings

import lightgbm as lgb
import numpy as np
import pandas as pd

from .config import load_config
from .features import FEATURES_FULL, FEATURES_NO_OTB, PropertyGrid

log = logging.getLogger(__name__)


def seasonal_naive(df: pd.DataFrame, col: str = "ly_final_occ", fallback: str = "recent_occ_28") -> np.ndarray:
    return df[col].fillna(df[fallback]).to_numpy()


def pickup(df: pd.DataFrame) -> np.ndarray:
    return df["pickup_fc_occ"].to_numpy()


def lgbm_params(overrides: dict | None = None) -> dict:
    p = dict(load_config()["model"]["lgbm"])
    p.update({"objective": "regression", "verbose": -1, "n_jobs": -1,
              "random_state": load_config()["seed"]})
    p.update(overrides or {})
    return p


def fit_lgbm(train: pd.DataFrame, features: list[str], target: str, params: dict | None = None
             ) -> lgb.LGBMRegressor:
    m = lgb.LGBMRegressor(**lgbm_params(params))
    tr = train[train[target].notna()]
    m.fit(tr[features], tr[target], categorical_feature=["property_code"])
    return m


def sarimax_forecast(g: PropertyGrid, cal: pd.DataFrame, origin_idx: int, horizon: int,
                     history_days: int = 730) -> np.ndarray:
    """Fit on daily occupancy up to the origin and forecast `horizon` days ahead."""
    from statsmodels.tsa.statespace.sarimax import SARIMAX

    lo = max(0, origin_idx - history_days + 1)
    y = g.final[lo:origin_idx + 1] / g.base_units
    ex = _exog(cal, g)
    X = ex.iloc[lo:origin_idx + 1].to_numpy(float)
    Xf = ex.iloc[origin_idx + 1:origin_idx + 1 + horizon].to_numpy(float)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            res = SARIMAX(y, exog=X, order=(1, 0, 1), trend="c",
                          enforce_stationarity=False, enforce_invertibility=False
                          ).fit(disp=False, maxiter=60)
            return np.asarray(res.forecast(steps=len(Xf), exog=Xf))
    except Exception as exc:  # noqa: BLE001 - any fit failure falls back to last year
        log.warning("sarimax failed for %s: %s", g.property_id, exc)
        return np.full(len(Xf), np.nan)


def _exog(cal: pd.DataFrame, g: PropertyGrid) -> pd.DataFrame:
    ex = cal[["doy_sin1", "doy_cos1", "doy_sin2", "doy_cos2", "doy_sin3", "doy_cos3",
              "is_holiday", "xmas_window", "event"]].copy()
    ex["thanksgiving"] = (cal["days_to_thanksgiving"].abs() <= 2).astype(int)
    for k in range(1, 7):
        ex[f"dow{k}"] = (cal["dow"] == k).astype(int)
    ex["closed"] = (g.units == 0).astype(int)
    return ex


def postprocess(pred: np.ndarray, df: pd.DataFrame) -> np.ndarray:
    p = np.clip(np.nan_to_num(pred, nan=0.0), 0.0, 1.0)
    return np.where(df["closed"].to_numpy() == 1, 0.0, p)


__all__ = ["seasonal_naive", "pickup", "fit_lgbm", "sarimax_forecast", "postprocess",
           "FEATURES_FULL", "FEATURES_NO_OTB"]
