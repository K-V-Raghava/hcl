"""Fit and postprocess the occupancy and cash forecasts compared by the D1 backtest."""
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
    """Use occupancy on the same weekday 52 weeks earlier.
    Recent observed occupancy supplies a fallback for missing historical values."""
    return df[col].fillna(df[fallback]).to_numpy()


def pickup(df: pd.DataFrame) -> np.ndarray:
    """Return the rooms already booked plus the historical late-booking estimate.
    This deterministic forecast competes with the trained occupancy models."""
    return df["pickup_fc_occ"].to_numpy()


def lgbm_params(overrides: dict | None = None) -> dict:
    """Combine frozen tree settings, the simulator seed and caller overrides.
    The smoke run bounds work with fewer trees and two CPU workers."""
    p = dict(load_config()["model"]["lgbm"])
    p.update({"objective": "regression", "verbose": -1, "n_jobs": 4,
              "random_state": load_config()["seed"]})
    p.update(overrides or {})
    return p


def fit_lgbm(train: pd.DataFrame, features: list[str], target: str, params: dict | None = None
             ) -> lgb.LGBMRegressor:
    """Fit one LightGBM regressor on rows with observed targets.
    The model treats the resort code as a categorical feature."""
    m = lgb.LGBMRegressor(**lgbm_params(params))
    tr = train[train[target].notna()]
    m.fit(tr[features], tr[target], categorical_feature=["property_code"])
    return m


def sarimax_forecast(g: PropertyGrid, cal: pd.DataFrame, origin_idx: int, horizon: int,
                     history_days: int = 730) -> np.ndarray:
    """Fit a per-resort seasonal regression using history observed by this origin.
    Numerical fit failures yield missing values for the seasonal-naive fallback."""
    from statsmodels.tsa.statespace.sarimax import SARIMAX

    lo = max(0, origin_idx - history_days + 1)
    y = g.final[lo:origin_idx + 1] / g.base_units
    ex = _exog(cal, g, origin_idx)
    X = ex.iloc[lo:origin_idx + 1].to_numpy(float)
    Xf = ex.iloc[origin_idx + 1:origin_idx + 1 + horizon].to_numpy(float)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            res = SARIMAX(y, exog=X, order=(1, 0, 1), trend="c",
                          enforce_stationarity=False, enforce_invertibility=False
                          ).fit(disp=False, maxiter=60)
            return np.asarray(res.forecast(steps=len(Xf), exog=Xf))
    except (ValueError, np.linalg.LinAlgError, FloatingPointError) as exc:
        log.warning("sarimax failed for %s: %s", g.property_id, exc)
        return np.full(len(Xf), np.nan)


def _exog(cal: pd.DataFrame, g: PropertyGrid, origin_idx: int) -> pd.DataFrame:
    """Build deterministic SARIMAX covariates visible at the forecast origin.
    Future closures enter the regressors on their announcement day."""
    ex = cal[["doy_sin1", "doy_cos1", "doy_sin2", "doy_cos2", "doy_sin3", "doy_cos3",
              "is_holiday", "xmas_window", "event"]].copy()
    ex["thanksgiving"] = (cal["days_to_thanksgiving"].abs() <= 2).astype(int)
    for k in range(1, 7):
        ex[f"dow{k}"] = (cal["dow"] == k).astype(int)
    ex["closed"] = (g.closure_announced <= origin_idx).astype(int)
    return ex


def postprocess(pred: np.ndarray, df: pd.DataFrame) -> np.ndarray:
    """Bound predicted occupancy and apply announced closures.
    Every candidate uses these same feasibility rules before scoring."""
    p = np.clip(np.nan_to_num(pred, nan=0.0), 0.0, 1.0)
    return np.where(df["closed"].to_numpy() == 1, 0.0, p)


__all__ = ["seasonal_naive", "pickup", "fit_lgbm", "sarimax_forecast", "postprocess",
           "FEATURES_FULL", "FEATURES_NO_OTB"]
