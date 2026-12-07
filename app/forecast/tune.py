"""Compare residual-model settings on synthetic outcomes available before model selection."""
from __future__ import annotations

import itertools
import json
import logging

import pandas as pd

from . import backtest, features
from . import models as M
from .config import as_of, load_config, paths
from .metrics import wape
from .pipeline import prepare_synthetic

log = logging.getLogger(__name__)
GRID = {"num_leaves": [15, 63], "min_child_samples": [200, 1000],
        "lr_trees": [(0.03, 300), (0.08, 250)], "colsample_bytree": [0.5, 0.8]}


def validation_origins(last_known: pd.Timestamp) -> list[pd.Timestamp]:
    """Place the last tuning outcome on or before the first selection origin.
    All settings are therefore chosen using labels available at the start of selection."""
    cfg = load_config()
    horizon = cfg["horizon_days"]
    folds = cfg["model"]["backtest"]
    first = backtest.backtest_origins(last_known, horizon, folds["synthetic_origins"], folds["step_days"])[0]
    return [first - pd.Timedelta(days=horizon + k * folds["step_days"]) for k in (2, 1, 0)]


def run() -> dict:
    """Compare a fixed hyperparameter grid on ten canonical synthetic resorts.
    Save the ranking separately from the active model bundle for review."""
    b, props, clo, ev, _, _ = prepare_synthetic(paths().db, limit=10)
    lk = pd.Timestamp(as_of()) - pd.Timedelta(days=1)
    val = validation_origins(lk)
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
    out = {"validation_origins": [str(origin.date()) for origin in val], "resorts": props.property_id.tolist(),
           "grid": grid, "mean_wape": r.round(5).to_dict(), "best": best,
           "best_params": grid[int(best.split("_")[1])]}
    paths().artifacts.mkdir(parents=True, exist_ok=True)
    (paths().artifacts / "tuning.json").write_text(json.dumps(out, indent=1))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    log.info("Best residual-model settings: %s", run()["best_params"])
