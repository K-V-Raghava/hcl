"""Rolling-origin backtest: the honest way to compare forecasting approaches.

For each test origin T (end of day T):
  * training rows are (origin, stay date) pairs with origin < stay date <= T, so every target
    was already observed at T, and every feature was built from data dated <= its own origin;
  * the test rows are the 90 stay dates after T, forecast from information at T only.
This mimics running the model every four weeks in production. A random train/test split would
leak future demand into training and overstate accuracy.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

import numpy as np
import pandas as pd

from . import models as M
from .features import FEATURES_FULL, FEATURES_NO_OTB, PropertyGrid
from .metrics import band_of, score

log = logging.getLogger(__name__)

OCC_MODELS = ["seasonal_naive", "pickup", "sarimax", "lgbm_no_otb", "lgbm_full", "lgbm_residual",
              "ensemble"]
CACHE_VERSION = 2  # bump when model outputs change
REV_MODELS = ["rev_seasonal_naive", "rev_lgbm_full"]


def backtest_origins(last_known: pd.Timestamp, horizon: int, n: int, step: int) -> list[pd.Timestamp]:
    last = last_known - pd.Timedelta(days=horizon)
    return [last - pd.Timedelta(days=step * k) for k in range(n)][::-1]


def run(feats: pd.DataFrame, grids: dict[str, PropertyGrid], cals: dict[str, pd.DataFrame],
        origins: list[pd.Timestamp], horizon: int, use_sarimax: bool = True,
        lgbm_params: dict | None = None, cache_dir: Path | None = None,
        cache_tag: str = "") -> pd.DataFrame:
    """Backtest every origin. With `cache_dir`, each origin's predictions are saved, so an
    interrupted run resumes where it stopped (the cache key includes settings and data size)."""
    preds = []
    key = hashlib.sha256(json.dumps([CACHE_VERSION, cache_tag, len(feats), use_sarimax, lgbm_params or {}],
                                    sort_keys=True, default=str).encode()).hexdigest()[:10]
    for T in origins:
        t0 = time.time()
        cp = cache_dir / f"bt_{key}_{T.date()}.pkl" if cache_dir else None
        if cp is not None and cp.exists():
            preds.append(pd.read_pickle(cp))
            log.info("origin %s: loaded from cache", T.date())
            continue
        train = feats[(feats.origin < T) & (feats.stay_date <= T) & feats.y_occ.notna()]
        test = feats[(feats.origin == T) & (feats.h <= horizon)].copy()
        if test.empty:
            log.warning("no test rows at %s", T)
            continue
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
            s = pd.concat(sar)
            test["sarimax"] = M.postprocess(s.fillna(test["seasonal_naive"]).to_numpy(), test)
        else:
            test["sarimax"] = np.nan
        r_full = M.fit_lgbm(train, FEATURES_FULL, "y_rev", lgbm_params)
        test["rev_lgbm_full"] = np.clip(r_full.predict(test[FEATURES_FULL]), 0, None)
        test["rev_seasonal_naive"] = test["ly_final_rev"].fillna(0).to_numpy()
        test.loc[test.closed == 1, ["rev_lgbm_full", "rev_seasonal_naive"]] = 0.0
        if cp is not None:
            cp.parent.mkdir(parents=True, exist_ok=True)
            test.to_pickle(cp)
        preds.append(test)
        log.info("origin %s: train %d rows, test %d rows, %.1fs", T.date(), len(train), len(test),
                 time.time() - t0)
    keep = ["property_id", "origin", "stay_date", "h", "units", "y_occ", "y_rev", "otb_occ",
            *OCC_MODELS, *REV_MODELS]
    return pd.concat(preds, ignore_index=True)[keep]


def summarize(pred: pd.DataFrame, bands: list[list[int]]) -> dict:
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
    """Empirical (split-conformal style) intervals from backtest residuals, by horizon band.

    Quantiles are learned on the first half of origins and coverage is checked on the second
    half, so the reported coverage is out-of-sample. Production uses all origins.
    """
    p = pred.assign(band=band_of(pred["h"], bands), res=pred[target] - pred[model])
    origins = sorted(p.origin.unique())
    first = p[p.origin.isin(origins[: len(origins) // 2])]
    second = p[p.origin.isin(origins[len(origins) // 2:])]
    calib, coverage = {}, {}
    for band, g in first.groupby("band"):
        lo, hi = np.quantile(g.res, q)
        s = second[second.band == band]
        f = s[model]
        inside = (s[target] >= np.clip(f + lo, *clip)) & (s[target] <= np.clip(f + hi, *clip))
        coverage[band] = round(float(inside.mean()), 3)
    for band, g in p.groupby("band"):
        lo, hi = np.quantile(g.res, q)
        calib[band] = [round(float(lo), 4), round(float(hi), 4)]
    return calib, coverage
