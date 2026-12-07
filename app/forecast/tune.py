"""Hyperparameter search for the LightGBM models on a validation window that ends BEFORE the
backtest window, so the backtest stays an untouched test set.

    python -m app.forecast.tune      # writes artifacts/forecast/tuning.json

What the knobs do (and what we found on 2026-12-07, 10 resorts, 3 validation origins):
  num_leaves        - tree complexity. 15 beat 63: the leftover error after pickup is mostly
                      noise, and bigger trees memorise it.
  min_child_samples - minimum rows per leaf; a regulariser. 200 slightly beat 1000.
  learning_rate / n_estimators - slower learning with fewer trees generalised better.
  colsample_bytree  - share of features per tree; 0.5 stops the model leaning only on
                      the pickup feature.
"""
from __future__ import annotations

import itertools
import json
import logging
import sqlite3

import pandas as pd

from . import data_synthetic, features
from . import models as M
from .config import as_of, load_config, paths
from .metrics import wape

log = logging.getLogger(__name__)
GRID = {"num_leaves": [15, 63], "min_child_samples": [200, 1000],
        "lr_trees": [(0.03, 300), (0.08, 250)], "colsample_bytree": [0.5, 0.8]}
VALIDATION_ORIGINS = ["2025-03-05", "2025-05-28", "2025-08-20"]


def run() -> dict:
    conn = sqlite3.connect(paths().db)
    raw, inv, clo, ev = data_synthetic.load_raw(conn)
    b, _ = data_synthetic.clean(raw)
    props = data_synthetic.properties_from_inventory(inv).iloc[::4]
    b = b[b.property_id.isin(props.property_id)]
    lk = pd.Timestamp(as_of()) - pd.Timedelta(days=1)
    val = [pd.Timestamp(v) for v in VALIDATION_ORIGINS]
    f, _, _ = features.build_features(b, props, pd.Timestamp(load_config()["history_start"]) - pd.Timedelta(days=31),
                                      lk + pd.Timedelta(days=150), lk, 90, 7,
                                      pd.Timestamp("2024-01-31"), clo, ev, extra_origins=val)
    grid = [dict(num_leaves=a, min_child_samples=b_, learning_rate=lr, n_estimators=n, colsample_bytree=c)
            for a, b_, (lr, n), c in itertools.product(*GRID.values())]
    rows = []
    for T in val:
        tr = f[(f.origin < T) & (f.stay_date <= T) & f.y_occ.notna()]
        te = f[f.origin == T]
        u = te.units.to_numpy()
        y = te.y_occ.to_numpy() * u
        rows += [{"config": "pickup", "origin": str(T.date()), "wape": wape(y, M.postprocess(M.pickup(te), te) * u)},
                 {"config": "seasonal_naive", "origin": str(T.date()),
                  "wape": wape(y, M.postprocess(M.seasonal_naive(te), te) * u)}]
        for i, p in enumerate(grid):
            m = M.fit_lgbm(tr.assign(y_res=tr.y_occ - tr.pickup_fc_occ), M.FEATURES_FULL, "y_res", p)
            pr = M.postprocess(te.pickup_fc_occ.to_numpy() + m.predict(te[M.FEATURES_FULL]), te)
            rows.append({"config": f"residual_{i}", "origin": str(T.date()), "wape": wape(y, pr * u)})
    r = pd.DataFrame(rows).groupby("config").wape.mean().sort_values()
    best = r.drop(["pickup", "seasonal_naive"]).index[0]
    out = {"validation_origins": VALIDATION_ORIGINS, "resorts": props.property_id.tolist(),
           "grid": grid, "mean_wape": r.round(5).to_dict(), "best": best,
           "best_params": grid[int(best.split("_")[1])]}
    (paths().artifacts / "tuning.json").write_text(json.dumps(out, indent=1))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(run(), indent=1)[:2000])
