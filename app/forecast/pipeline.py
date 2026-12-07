"""Backtest synthetic resort demand and publish a versioned forecast artifact bundle.
The batch reads catalog identities from D2 and trains without network access."""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from . import backtest, calibrate, data_synthetic, generate, recommend, registry
from . import models as M
from .config import REPO_ROOT, as_of, load_config, paths
from .features import FEATURES_FULL, build_features
from .metrics import band_of
from .quality import QualityReport

log = logging.getLogger("forecast.pipeline")
CANDIDATES = ["ensemble", "lgbm_residual", "lgbm_full", "pickup"]


@dataclass
class RunSettings:
    fast: bool = False
    sarimax: bool = True
    resorts: int | None = None
    origins: int | None = None
    lgbm: dict = field(default_factory=dict)

    @classmethod
    def from_mode(cls, fast: bool) -> "RunSettings":
        """Select the catalog size and model budget for the run.
        The smoke profile still evaluates all three horizon bands."""
        if fast:
            return cls(fast=True, sarimax=False, resorts=10, origins=4,
                       lgbm={"n_estimators": 80, "n_jobs": 2})
        return cls()


def thresholds() -> dict:
    """Load the release thresholds shared with the offline gate.
    Keep the smoke profile separate from full-batch acceptance."""
    return yaml.safe_load((REPO_ROOT / "evaluation" / "forecast_thresholds.yaml").read_text())


def prepare_synthetic(db_path: Path, limit: int | None = None) -> tuple[
    pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, QualityReport, dict
]:
    """Simulate anew from the platform catalog and frozen calibration assumptions.
    Only the catalog reader opens the shared database, in read-only mode."""
    catalog = data_synthetic.load_catalog(db_path, limit)
    raw, inventory, closures, events, summary = generate.generate(catalog, calibrate.DEFAULTS)
    bookings, report = data_synthetic.clean(raw, inventory.set_index("resort_id").base_adr_usd)
    return bookings, data_synthetic.properties_from_inventory(inventory), closures, events, report, summary


def run_track(name: str, bookings: pd.DataFrame, props: pd.DataFrame, start: pd.Timestamp,
              end: pd.Timestamp, last_known: pd.Timestamp, n_origins: int, step: int,
              first_origin: pd.Timestamp, origin_step: int, closures: pd.DataFrame,
              events: pd.DataFrame, sarimax: bool = True, lgbm: dict | None = None) -> dict:
    """Select a method on early forecast origins and score it on later origins.
    The selection period ends after all its 90-day outcomes have become observable."""
    cfg = load_config()
    H = cfg["horizon_days"]
    bands = cfg["horizon_bands"]
    origins = backtest.backtest_origins(last_known, H, n_origins, step)
    t0 = time.time()
    feats, grids, cals = build_features(bookings, props, start, end, last_known, H, origin_step,
                                        first_origin, closures, events,
                                        extra_origins=origins + [last_known])
    log.info("[%s] features %s in %.1fs", name, feats.shape, time.time() - t0)
    pred = backtest.run(feats, grids, cals, origins, H, use_sarimax=sarimax, lgbm_params=lgbm)
    split = len(origins) // 2
    selection = pred[pred.origin.isin(origins[:split])]
    holdout = pred[pred.origin.isin(origins[split:])]
    summ = backtest.summarize(holdout, bands)
    occ = backtest.summarize(selection, bands)["occupancy"]
    wape_all = occ[occ.band == "all"].set_index("model")["wape"]
    method = min((m for m in CANDIDATES if m in wape_all), key=lambda m: wape_all[m])
    iv_occ, cov_occ = backtest.residual_intervals(pred, method, bands, tuple(cfg["model"]["interval"]))
    iv_rev, cov_rev = backtest.residual_intervals(pred, "rev_lgbm_full", bands,
                                                  tuple(cfg["model"]["interval"]), "y_rev", (0, np.inf))
    return {"name": name, "feats": feats, "grids": grids, "pred": pred, "summary": summ,
            "method": method, "origins": [str(o.date()) for o in origins[split:]],
            "selection_origins": [str(o.date()) for o in origins[:split]], "rows_scored": len(holdout),
            "intervals": {"occupancy": iv_occ, "revenue_per_unit": iv_rev},
            "coverage": {"occupancy": cov_occ, "revenue_per_unit": cov_rev}}


def gate_check(track: dict, profile: str, forecast: pd.DataFrame, resort_ids: list[str], clock: date) -> dict:
    """Check held-out accuracy, bias, coverage and every forecasted resort-day.
    Only a candidate passing these checks may become the serving bundle."""
    rules = thresholds()
    th = rules[profile]
    method = track["method"]
    occ = track["summary"]["occupancy"]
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
    bias = float(occ.loc[(occ.model == method) & (occ.band == "all"), "bias"].iloc[0])
    coverage = track["coverage"]["occupancy"]
    bands = {f"{lo}-{hi}" for lo, hi in load_config()["horizon_bands"]}
    checks["coverage_ok"] = set(coverage) == bands and all(
        rules["interval"]["min_coverage"] <= value <= rules["interval"]["max_coverage"]
        for value in coverage.values()
    )
    checks["bias_ok"] = abs(bias) <= rules["validity"]["max_abs_bias"]
    checks["forecast_valid"] = valid_forecast(forecast, resort_ids, clock, rules["validity"]["horizon_days"])
    checks["passed"] = bool(improvement >= th["min_improvement_vs_naive"]
                            and w.loc[method, far] <= w.loc["seasonal_naive", far]
                            and checks["coverage_ok"] and checks["bias_ok"] and checks["forecast_valid"])
    return checks


# ---------------------------------------------------------------- final forecast
def final_forecast(track: dict, last_known: pd.Timestamp, lgbm: dict | None = None) -> tuple[pd.DataFrame, dict]:
    """Refit through the last completed stay and predict the next 90 days.
    Return the daily occupancy and revenue ranges with the fitted estimators."""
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
    fc.loc[closed, ["occ_p10", "occ_p50", "occ_p90", "cash_revenue_usd_p10",
                    "cash_revenue_usd_p50", "cash_revenue_usd_p90"]] = 0.0
    importance = (pd.Series(m_occ.booster_.feature_importance("gain"), index=FEATURES_FULL)
                  .sort_values(ascending=False))
    importance = (importance / importance.sum()).round(4).head(15).to_dict()
    return fc, {"models": {"occupancy_lgbm": m_occ, "revenue_lgbm": m_rev}, "importance": importance}


# ---------------------------------------------------------------- outputs
def _records(df: pd.DataFrame) -> list[dict]:
    """Convert a result frame to JSON-safe dictionaries.
    Format stay dates as the platform ISO date and preserve missing values as null."""
    out = df.copy()
    for c in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[c]):
            out[c] = out[c].dt.strftime("%Y-%m-%d")
    return json.loads(out.to_json(orient="records", double_precision=4))


def valid_forecast(fc: pd.DataFrame, resort_ids: list[str], clock: date, horizon: int) -> bool:
    """Validate the exact catalog-by-horizon grid and numeric intervals.
    The release gate rejects duplicated, missing, shifted or nonfinite resort-days."""
    expected = pd.MultiIndex.from_product([resort_ids, range(1, horizon + 1)])
    actual = pd.MultiIndex.from_frame(fc[["property_id", "h"]])
    dates = pd.Timestamp(clock) + pd.to_timedelta(fc.h - 1, unit="D")
    if fc.empty or not actual.is_unique or not actual.sort_values().equals(expected.sort_values()):
        return False
    if not fc.stay_date.eq(dates).all():
        return False
    for prefix in ("occ", "cash_revenue_usd"):
        values = fc[[f"{prefix}_p10", f"{prefix}_p50", f"{prefix}_p90"]].to_numpy()
        if not np.isfinite(values).all() or (values < 0).any() or (np.diff(values, axis=1) < 0).any():
            return False
        if prefix == "occ" and (values > 1).any():
            return False
    return True


def main(argv: list[str] | None = None) -> dict:
    """Parse the forecast batch command and report a failed release to the shell.
    The legacy regenerate and skip-public flags remain accepted by existing scripts."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fast", action="store_true")
    ap.add_argument("--regenerate", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--skip-public", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    report = run(RunSettings.from_mode(a.fast))
    if not report["synthetic"]["gate"]["passed"]:
        raise SystemExit("Forecast candidate failed the release gate")
    return report


def run(s: RunSettings) -> dict:
    """Train one candidate and publish it only after the local release checks pass.
    Write a complete version directory before atomically switching its serving pointer."""
    cfg = load_config()
    locations = paths()
    clock = as_of()
    last_known = pd.Timestamp(clock) - pd.Timedelta(days=1)
    t_start = time.time()
    out: dict = {"as_of": str(clock), "mode": "fast" if s.fast else "full",
                 "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "data_note": "Synthetic GRI resort demand."}
    b, props, clo, ev, rep, gen = prepare_synthetic(locations.db, s.resorts)
    quality = {"synthetic": rep.to_dict()}
    out["generator"] = gen
    out["resort_ids"] = props.property_id.tolist()
    syn = run_track("synthetic", b, props, pd.Timestamp(cfg["history_start"]) - pd.Timedelta(days=31),
                    last_known + pd.Timedelta(days=150), last_known,
                    s.origins or cfg["model"]["backtest"]["synthetic_origins"],
                    cfg["model"]["backtest"]["step_days"], pd.Timestamp(cfg["history_start"]) + pd.Timedelta(days=395),
                    14 if s.fast else cfg["model"]["origin_step_days"], clo, ev,
                    sarimax=s.sarimax, lgbm=s.lgbm)
    fc, extra = final_forecast(syn, last_known, s.lgbm)
    gate = gate_check(syn, "fast" if s.fast else "synthetic", fc, out["resort_ids"], clock)
    out["synthetic"] = _track_report(syn, gate)
    token_resorts = set(props.loc[props.accepts_tokens, "property_id"])
    rec = recommend.recommend(fc, token_resorts)
    summ = recommend.resort_summary(fc, props)
    version = registry.new_version(registry.data_fingerprint(b, props, clo, ev))
    artifacts = locations.artifacts / "runs" / version
    artifacts.mkdir(parents=True, exist_ok=False)
    meta = {"version": version, "created_at": out["generated_at"], "as_of": str(clock),
            "method": syn["method"], "features": FEATURES_FULL, "params": M.lgbm_params(s.lgbm),
            "gate_passed": gate["passed"], "wape_all": out["synthetic"]["wape"]["all"][syn["method"]],
            "metrics": {f"wape_{k}_{m}": v for k, d in out["synthetic"]["wape"].items() for m, v in d.items()},
            "intervals": syn["intervals"], "feature_importance": extra["importance"], "mode": out["mode"]}

    out.update({"model_version": version, "method": syn["method"],
                "feature_importance": extra["importance"],
                "runtime_s": round(time.time() - t_start, 1)})
    (artifacts / "data_quality.json").write_text(json.dumps(quality, indent=1))
    (artifacts / "backtest.json").write_text(json.dumps(out, indent=1, default=str))
    names = props.set_index("property_id")[["name", "region", "climate"]]
    fc_out = fc.join(names, on="property_id")
    (artifacts / "forecast.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "method": syn["method"],
         "rows": _records(fc_out)}, indent=0))
    (artifacts / "recommendations.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "rows": _records(rec)}, indent=1))
    (artifacts / "summary.json").write_text(json.dumps(
        {"as_of": str(clock), "model_version": version, "rows": _records(summ)}, indent=1))
    syn["pred"].to_csv(artifacts / "backtest_predictions_synthetic.csv.gz", index=False)
    registry.save(artifacts, version, extra["models"], meta, champion=gate["passed"])
    if gate["passed"]:
        pointer = locations.artifacts / f".{version}.json"
        pointer.write_text(json.dumps({"version": version}), encoding="utf-8")
        target = "smoke.json" if s.fast else "current.json"
        os.replace(pointer, locations.artifacts / target)
    log.info("done in %.1fs: method=%s gate=%s bundle=%s", time.time() - t_start,
             syn["method"], gate["passed"], artifacts)
    return out


def _track_report(t: dict, gate: dict) -> dict:
    """Serialize held-out metrics and the earlier dates used for method selection.
    Keep the number of scored rows separate from the calibration sample size."""
    occ, rev = t["summary"]["occupancy"], t["summary"]["revenue"]
    def pv(table: pd.DataFrame, metric: str) -> dict:
        """Group one metric by horizon band and model.
        Convert numpy scalars to ordinary JSON numbers for the API."""
        values = table.pivot(index="model", columns="band", values=metric)
        return {band: {model: round(float(value), 6) for model, value in scores.items()}
                for band, scores in values.to_dict().items()}

    return {"selection_origins": t["selection_origins"], "origins": t["origins"], "method": t["method"], "gate": gate,
            "wape": pv(occ, "wape"), "mae": pv(occ, "mae"), "rmse": pv(occ, "rmse"),
            "mape": pv(occ, "mape"), "bias": pv(occ, "bias"), "revenue_wape": pv(rev, "wape"),
            "intervals": t["intervals"], "interval_coverage_out_of_sample": t["coverage"],
            "rows_scored": t["rows_scored"]}


if __name__ == "__main__":
    main()
