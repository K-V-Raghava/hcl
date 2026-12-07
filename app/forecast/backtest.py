"""Fit each rolling-origin model on completed stays and evaluate future stays.
Separate selection and scoring origins by a full forecast horizon."""
from __future__ import annotations

import logging
import time

import numpy as np
import pandas as pd

from . import models as M
from .features import FEATURES_FULL, FEATURES_NO_OTB, PropertyGrid
from .metrics import band_of, score

log = logging.getLogger(__name__)

OCC_MODELS = ["seasonal_naive", "pickup", "sarimax", "lgbm_no_otb", "lgbm_full", "lgbm_residual",
              "ensemble"]
REV_MODELS = ["rev_seasonal_naive", "rev_lgbm_full"]


def backtest_origins(last_known: pd.Timestamp, horizon: int, n: int, step: int) -> list[pd.Timestamp]:
    """Build selection dates followed by holdout dates with fully observed outcomes.
    Leave enough time between halves for the last selection stay to complete."""
    if n < 2 or horizon < 1 or step < 1:
        raise ValueError("Backtesting requires two origins and positive horizon and step.")
    last = last_known - pd.Timedelta(days=horizon)
    origins = [last - pd.Timedelta(days=step * k) for k in reversed(range(n))]
    gap = pd.Timedelta(days=max(0, horizon - step))
    return [origin - gap if i < n // 2 else origin for i, origin in enumerate(origins)]


def run(feats: pd.DataFrame, grids: dict[str, PropertyGrid], cals: dict[str, pd.DataFrame],
        origins: list[pd.Timestamp], horizon: int, use_sarimax: bool = True,
        lgbm_params: dict | None = None) -> pd.DataFrame:
    """Predict one future horizon per origin using only outcomes available at that origin.
    Recompute each fold from its inputs so revised bookings cannot reuse stale predictions."""
    preds = []
    for T in origins:
        t0 = time.time()
        train = feats[(feats.origin < T) & (feats.stay_date <= T) & feats.y_occ.notna()]
        test = feats[(feats.origin == T) & (feats.h <= horizon)].copy()
        if test.empty:
            raise ValueError(f"No forecast rows at required origin {T.date()}")
        test["seasonal_naive"] = M.postprocess(M.seasonal_naive(test), test)
        test["pickup"] = M.postprocess(M.pickup(test), test)
        m_full = M.fit_lgbm(train, FEATURES_FULL, "y_occ", lgbm_params)
        m_no = M.fit_lgbm(train, FEATURES_NO_OTB, "y_occ", lgbm_params)
        test["lgbm_full"] = M.postprocess(m_full.predict(test[FEATURES_FULL]), test)
        test["lgbm_no_otb"] = M.postprocess(m_no.predict(test[FEATURES_NO_OTB]), test)
        m_res = M.fit_lgbm(train.assign(y_res=train.y_occ - train.pickup_fc_occ), FEATURES_FULL,
                           "y_res", lgbm_params)
        test["lgbm_residual"] = M.postprocess(test["pickup_fc_occ"] + m_res.predict(test[FEATURES_FULL]), test)
        test["ensemble"] = M.postprocess((test["lgbm_full"] + test["pickup"]) / 2, test)
        if use_sarimax:
            sar = []
            for pid, g_rows in test.groupby("property_id", sort=False):
                g = grids[pid]
                o_idx = int((T - g.days[0]).days)
                f = M.sarimax_forecast(g, cals[pid], o_idx, horizon)
                idx = g_rows["h"].to_numpy() - 1
                sar.append(pd.Series(f[idx], index=g_rows.index))
            s = pd.concat(sar).reindex(test.index)
            test["sarimax"] = M.postprocess(s.fillna(test["seasonal_naive"]).to_numpy(), test)
        else:
            test["sarimax"] = np.nan
        r_full = M.fit_lgbm(train, FEATURES_FULL, "y_rev", lgbm_params)
        test["rev_lgbm_full"] = np.clip(r_full.predict(test[FEATURES_FULL]), 0, None)
        test["rev_seasonal_naive"] = test["ly_final_rev"].fillna(0).to_numpy()
        test.loc[test.closed == 1, ["rev_lgbm_full", "rev_seasonal_naive"]] = 0.0
        preds.append(test)
        log.info("origin %s: train %d rows, test %d rows, %.1fs", T.date(), len(train), len(test),
                 time.time() - t0)
    keep = ["property_id", "origin", "stay_date", "h", "units", "closed", "y_occ", "y_rev", "otb_occ",
            *OCC_MODELS, *REV_MODELS]
    return pd.concat(preds, ignore_index=True)[keep]


def summarize(pred: pd.DataFrame, bands: list[list[int]]) -> dict:
    """Score each available model in room nights or cash revenue.
    Return horizon bands and a size-weighted total for the chosen set of origins."""
    occ_models = [m for m in OCC_MODELS if pred[m].notna().all()]
    occ = score(pred, occ_models, bands, "y_occ")
    rv = pred.drop(columns=["seasonal_naive", "lgbm_full"]).rename(
        columns={"rev_seasonal_naive": "seasonal_naive", "rev_lgbm_full": "lgbm_full"})
    rev = score(rv,
                ["seasonal_naive", "lgbm_full"], bands, "y_rev")
    return {"occupancy": occ, "revenue": rev}


def residual_intervals(pred: pd.DataFrame, model: str, bands: list[list[int]],
                       q: tuple[float, float], target: str = "y_occ",
                       clip: tuple[float, float] = (0.0, 1.0)) -> tuple[dict, dict]:
    """Calibrate on earlier residuals and measure coverage on later forecast origins.
    Refit the production ranges on all completed backtest residuals after scoring."""
    p = pred.assign(band=band_of(pred["h"], bands), res=pred[target] - pred[model])
    origins = sorted(p.origin.unique())
    first = p[p.origin.isin(origins[: len(origins) // 2])]
    second = p[p.origin.isin(origins[len(origins) // 2:])]
    if first.empty or second.empty or first.stay_date.max() > second.origin.min():
        raise ValueError("Calibration outcomes must be observed by the first holdout origin.")
    calib, coverage = {}, {}
    for band, g in first.groupby("band"):
        lo, hi = np.quantile(g.res, q)
        lo, hi = min(lo, 0.0), max(hi, 0.0)
        s = second[second.band == band]
        f = s[model]
        lower = np.where(s.closed == 1, 0, np.clip(f + lo, *clip))
        upper = np.where(s.closed == 1, 0, np.clip(f + hi, *clip))
        coverage[band] = float(s[target].between(lower, upper).mean())
    for band, g in p.groupby("band"):
        lo, hi = np.quantile(g.res, q)
        calib[band] = [round(min(float(lo), 0.0), 4), round(max(float(hi), 0.0), 4)]
    return calib, coverage
