"""D1 end-to-end pipeline: data -> quality -> features -> backtest -> champion -> forecast -> actions.

    python -m app.forecast.pipeline            # full run (about 15 minutes on a laptop)
    python -m app.forecast.pipeline --fast     # CI/smoke mode: 10 resorts, 4 origins, no SARIMAX
    python -m app.forecast.pipeline --regenerate   # rebuild the synthetic booking tables first

Outputs (all JSON/CSV, cached per AS_OF like D3):
    artifacts/forecast/{data_quality,calibration,backtest,forecast,recommendations,summary}.json
    artifacts/forecast/models/<version>/  + registry.json
    gri.db tables occupancy_forecast and forecast_recommendations (read by the API and by D2/D4)
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from . import backtest, calibrate, data_public, data_synthetic, generate, recommend, registry
from . import models as M
from .config import REPO_ROOT, as_of, load_config, paths
from .features import FEATURES_FULL, build_features
from .metrics import band_of

log = logging.getLogger("forecast.pipeline")
CANDIDATES = ["ensemble", "lgbm_residual", "lgbm_full", "pickup"]


@dataclass
class RunSettings:
    fast: bool = False
    regenerate: bool = False
    skip_public: bool = False
    sarimax: bool = True
    resorts: int | None = None
    origins: int | None = None
    lgbm: dict = field(default_factory=dict)

    @classmethod
    def from_mode(cls, fast: bool, **kw) -> "RunSettings":
        if fast:
            return cls(fast=True, sarimax=False, resorts=10, origins=4, **kw)
        return cls(**kw)


def thresholds() -> dict:
    return yaml.safe_load((REPO_ROOT / "evaluation" / "forecast_thresholds.yaml").read_text())


# ---------------------------------------------------------------- data
def prepare_public() -> tuple[pd.DataFrame, pd.DataFrame, data_public.QualityReport]:
    raw = data_public.load_raw()
    return data_public.clean(raw)


def prepare_synthetic(conn: sqlite3.Connection, cal: dict, regenerate: bool):
    have = conn.execute("SELECT 1 FROM sqlite_master WHERE name='stay_bookings'").fetchone()
    gen_summary = None
    if regenerate or not have:
        gen_summary = generate.generate(conn, cal)
    raw, inv, clo, ev = data_synthetic.load_raw(conn)
    bookings, rep = data_synthetic.clean(raw)
    props = data_synthetic.properties_from_inventory(inv)
    return bookings, props, clo, ev, rep, gen_summary


# ---------------------------------------------------------------- one track
def run_track(name: str, bookings, props, start, end, last_known, n_origins, step, first_origin,
              origin_step, closures=None, events=None, sarimax=True, lgbm=None) -> dict:
    cfg = load_config()
    H = cfg["horizon_days"]
    bands = cfg["horizon_bands"]
    origins = backtest.backtest_origins(last_known, H, n_origins, step)
    t0 = time.time()
    feats, grids, cals = build_features(bookings, props, start, end, last_known, H, origin_step,
                                        first_origin, closures, events,
                                        extra_origins=origins + [last_known])
    log.info("[%s] features %s in %.1fs", name, feats.shape, time.time() - t0)
    pred = backtest.run(feats, grids, cals, origins, H, use_sarimax=sarimax, lgbm_params=lgbm,
                        cache_dir=paths().artifacts / "cache", cache_tag=name)
    summ = backtest.summarize(pred, bands)
    occ = summ["occupancy"]
    wape_all = occ[occ.band == "all"].set_index("model")["wape"]
    method = min((m for m in CANDIDATES if m in wape_all), key=lambda m: wape_all[m])
    iv_occ, cov_occ = backtest.residual_intervals(pred, method, bands, tuple(cfg["model"]["interval"]))
    iv_rev, cov_rev = backtest.residual_intervals(pred, "rev_lgbm_full", bands,
                                                  tuple(cfg["model"]["interval"]), "y_rev", (0, np.inf))
    return {"name": name, "feats": feats, "grids": grids, "pred": pred, "summary": summ,
            "method": method, "origins": [str(o.date()) for o in origins],
            "intervals": {"occupancy": iv_occ, "revenue_per_unit": iv_rev},
            "coverage": {"occupancy": cov_occ, "revenue_per_unit": cov_rev}}


def gate_check(summary: dict, method: str, th: dict) -> dict:
    occ = summary["occupancy"]
    w = occ.pivot(index="model", columns="band", values="wape")
    naive_all, champ_all = w.loc["seasonal_naive", "all"], w.loc[method, "all"]
    improvement = 1 - champ_all / naive_all
    far = "61-90"
    checks = {
        "improvement_vs_naive": round(float(improvement), 4),
        "min_improvement": th["min_improvement_vs_naive"],
        "band_61_90_champion": round(float(w.loc[method, far]), 4),
        "band_61_90_naive": round(float(w.loc["seasonal_naive", far]), 4),
    }
    checks["passed"] = bool(improvement >= th["min_improvement_vs_naive"]
                            and w.loc[method, far] <= w.loc["seasonal_naive", far])
    return checks


# ---------------------------------------------------------------- final forecast
def final_forecast(track: dict, props: pd.DataFrame, last_known: pd.Timestamp, lgbm=None) -> tuple[pd.DataFrame, dict]:
    feats = track["feats"]
    train = feats[(feats.origin < feats.stay_date) & (feats.stay_date <= last_known) & feats.y_occ.notna()]
    now = feats[feats.origin == last_known].copy()
    method = track["method"]
    m_rev = M.fit_lgbm(train, FEATURES_FULL, "y_rev", lgbm)
    pk = M.postprocess(M.pickup(now), now)
    if method == "lgbm_residual":
        m_occ = M.fit_lgbm(train.assign(y_res=train.y_occ - train.pickup_fc_occ), FEATURES_FULL,
                           "y_res", lgbm)
        lg = M.postprocess(now["pickup_fc_occ"].to_numpy() + m_occ.predict(now[FEATURES_FULL]), now)
    else:
        m_occ = M.fit_lgbm(train, FEATURES_FULL, "y_occ", lgbm)
        lg = M.postprocess(m_occ.predict(now[FEATURES_FULL]), now)
    p50 = {"ensemble": (lg + pk) / 2, "lgbm_full": lg, "lgbm_residual": lg, "pickup": pk}[method]
    p50 = M.postprocess(p50, now)
    cfg = load_config()
    band = band_of(now["h"], cfg["horizon_bands"])
    iv = track["intervals"]["occupancy"]
    lo = np.array([iv[b][0] for b in band])
    hi = np.array([iv[b][1] for b in band])
    rev = np.clip(m_rev.predict(now[FEATURES_FULL]), 0, None)
    rev = np.where(now.closed.to_numpy() == 1, 0, rev)
    ivr = track["intervals"]["revenue_per_unit"]
    rlo = np.array([ivr[b][0] for b in band])
    rhi = np.array([ivr[b][1] for b in band])
    units = now["units"].to_numpy()
    fc = pd.DataFrame({
        "property_id": now.property_id.to_numpy(), "stay_date": now.stay_date.to_numpy(),
        "h": now.h.to_numpy(), "units": units,
        "occ_p10": np.clip(p50 + lo, 0, 1), "occ_p50": p50, "occ_p90": np.clip(p50 + hi, 0, 1),
        "otb_occ": now.otb_occ.to_numpy(), "ly_otb_occ": now.ly_otb_occ.to_numpy(),
        "ly_occ": now.ly_final_occ.to_numpy(),
        "cash_revenue_usd_p50": rev * units,
        "cash_revenue_usd_p10": np.clip(rev + rlo, 0, None) * units,
        "cash_revenue_usd_p90": np.clip(rev + rhi, 0, None) * units,
        "lgbm_occ": lg, "pickup_occ": pk,
    })
    closed = now.closed.to_numpy() == 1
    fc.loc[closed, ["occ_p10", "occ_p50", "occ_p90"]] = 0.0
    importance = (pd.Series(m_occ.booster_.feature_importance("gain"), index=FEATURES_FULL)
                  .sort_values(ascending=False))
    importance = (importance / importance.sum()).round(4).head(15).to_dict()
    return fc, {"models": {"occupancy_lgbm": m_occ, "revenue_lgbm": m_rev}, "importance": importance}


# ---------------------------------------------------------------- outputs
def _records(df: pd.DataFrame) -> list[dict]:
    out = df.copy()
    for c in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[c]):
            out[c] = out[c].dt.strftime("%Y-%m-%d")
    return json.loads(out.to_json(orient="records", double_precision=4))


def write_db(conn: sqlite3.Connection, fc: pd.DataFrame, rec: pd.DataFrame, version: str, clock) -> None:
    f = fc.assign(as_of=str(clock), model_version=version,
                  stay_date=fc.stay_date.dt.strftime("%Y-%m-%d"),
                  rooms_p50=(fc.occ_p50 * fc.units).round(1)).rename(columns={"property_id": "resort_id"})
    cols = ["resort_id", "as_of", "stay_date", "h", "occ_p10", "occ_p50", "occ_p90", "rooms_p50",
            "cash_revenue_usd_p50", "otb_occ", "ly_occ", "model_version"]
    with conn:
        conn.execute("DROP TABLE IF EXISTS occupancy_forecast")
        f[cols].to_sql("occupancy_forecast", conn, index=False)
        conn.execute("CREATE INDEX ix_of_resort_date ON occupancy_forecast(resort_id, stay_date)")
        conn.execute("DROP TABLE IF EXISTS forecast_recommendations")
        rec.rename(columns={"property_id": "resort_id"}).assign(as_of=str(clock), model_version=version
                   ).to_sql("forecast_recommendations", conn, index=False)


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fast", action="store_true")
    ap.add_argument("--regenerate", action="store_true")
    ap.add_argument("--skip-public", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    s = RunSettings.from_mode(a.fast, regenerate=a.regenerate, skip_public=a.skip_public)
    return run(s)


def run(s: RunSettings) -> dict:
    cfg = load_config()
    P = paths()
    P.artifacts.mkdir(parents=True, exist_ok=True)
    P.db.parent.mkdir(parents=True, exist_ok=True)
    clock = as_of()
    last_known = pd.Timestamp(clock) - pd.Timedelta(days=1)
    th = thresholds()
    t_start = time.time()
    out: dict = {"as_of": str(clock), "mode": "fast" if s.fast else "full",
                 "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "data_note": "Track A = real public hotel data (2 hotels). Track B = SYNTHETIC GRI data."}

    # Track A: real data, used to calibrate the simulator and to measure honest accuracy.
    cal = calibrate.DEFAULTS
    quality = {}
    if not s.skip_public:
        pub_b, pub_p, pub_rep = prepare_public()
        quality["public"] = pub_rep.to_dict()
        cal = calibrate.calibrate(pub_b)
        (P.artifacts / "calibration.json").write_text(json.dumps(cal, indent=1))
        pub_lk = pd.Timestamp("2017-08-31")
        pub = run_track("public", pub_b, pub_p, pd.Timestamp("2015-07-01"), pd.Timestamp("2017-12-31"),
                        pub_lk, s.origins or cfg["model"]["backtest"]["public_origins"],
                        cfg["model"]["backtest"]["step_days"], pd.Timestamp("2016-07-29"), 1,
                        sarimax=s.sarimax, lgbm=s.lgbm)
        out["public"] = _track_report(pub, gate_check(pub["summary"], pub["method"], th["public"]))
    elif (P.artifacts / "calibration.json").exists():
        cal = json.loads((P.artifacts / "calibration.json").read_text())

    # Track B: synthetic GRI resorts in the shared gri.db.
    conn = sqlite3.connect(P.db)
    b, props, clo, ev, rep, gen = prepare_synthetic(conn, cal, s.regenerate)
    quality["synthetic"] = rep.to_dict()
    if gen:
        out["generator"] = gen
    if s.resorts:
        props = props.head(s.resorts)
        b = b[b.property_id.isin(props.property_id)]
    syn = run_track("synthetic", b, props, pd.Timestamp(cfg["history_start"]) - pd.Timedelta(days=31),
                    last_known + pd.Timedelta(days=150), last_known,
                    s.origins or cfg["model"]["backtest"]["synthetic_origins"],
                    cfg["model"]["backtest"]["step_days"], pd.Timestamp(cfg["history_start"]) + pd.Timedelta(days=395),
                    14 if s.fast else cfg["model"]["origin_step_days"], clo, ev,
                    sarimax=s.sarimax, lgbm=s.lgbm)
    gate = gate_check(syn["summary"], syn["method"], th["fast" if s.fast else "synthetic"])
    out["synthetic"] = _track_report(syn, gate)

    fc, extra = final_forecast(syn, props, last_known, s.lgbm)
    rec = recommend.recommend(fc)
    summ = recommend.resort_summary(fc, props)
    version = registry.new_version(registry.data_fingerprint(b))
    meta = {"version": version, "created_at": out["generated_at"], "as_of": str(clock),
            "method": syn["method"], "features": FEATURES_FULL, "params": M.lgbm_params(s.lgbm),
            "gate_passed": gate["passed"], "wape_all": out["synthetic"]["wape"]["all"][syn["method"]],
            "metrics": {f"wape_{k}_{m}": v for k, d in out["synthetic"]["wape"].items() for m, v in d.items()},
            "intervals": syn["intervals"], "feature_importance": extra["importance"], "mode": out["mode"]}
    registry.save(P.artifacts, version, extra["models"], meta, champion=gate["passed"])
    write_db(conn, fc, rec, version, clock)
    conn.close()

    out.update({"model_version": version, "method": syn["method"],
                "feature_importance": extra["importance"],
                "runtime_s": round(time.time() - t_start, 1)})
    (P.artifacts / "data_quality.json").write_text(json.dumps(quality, indent=1))
    (P.artifacts / "backtest.json").write_text(json.dumps(out, indent=1, default=str))
    names = props.set_index("property_id")[["name", "region", "climate"]]
    fc_out = fc.join(names, on="property_id")
    (P.artifacts / "forecast.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "method": syn["method"],
         "rows": _records(fc_out)}, indent=0))
    (P.artifacts / "recommendations.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "rows": _records(rec)}, indent=1))
    (P.artifacts / "summary.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "rows": _records(summ)}, indent=1))
    syn["pred"].to_csv(P.artifacts / "backtest_predictions_synthetic.csv.gz", index=False)
    log.info("done in %.0fs: method=%s gate=%s", time.time() - t_start, syn["method"], gate["passed"])
    return out


def _track_report(t: dict, gate: dict) -> dict:
    occ, rev = t["summary"]["occupancy"], t["summary"]["revenue"]
    pv = lambda df, v: {b: {m: round(float(x), 4) for m, x in g.items()}  # noqa: E731
                        for b, g in df.pivot(index="model", columns="band", values=v).to_dict().items()}
    return {"origins": t["origins"], "method": t["method"], "gate": gate,
            "wape": pv(occ, "wape"), "mae": pv(occ, "mae"), "rmse": pv(occ, "rmse"),
            "mape": pv(occ, "mape"), "bias": pv(occ, "bias"), "revenue_wape": pv(rev, "wape"),
            "intervals": t["intervals"], "interval_coverage_out_of_sample": t["coverage"],
            "rows_scored": int(len(t["pred"]))}


if __name__ == "__main__":
    main()
