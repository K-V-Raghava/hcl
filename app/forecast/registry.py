"""File-based model registry (the D4 platform's model lifecycle, laptop edition).

Each training run gets a version id built from the data fingerprint and timestamp. Metrics,
parameters and the chosen method are stored with the model files. A candidate becomes the
champion only if the release gate passes (beats the seasonal-naive baseline by the margin in
evaluation/forecast_thresholds.yaml). If MLflow is installed and GRI_MLFLOW=1, the same
metadata is also logged to MLflow, so the platform can swap in a managed registry later
without changing this interface.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def data_fingerprint(*frames) -> str:
    h = hashlib.sha256()
    for f in frames:
        h.update(str(len(f)).encode())
        h.update(f.head(1000).to_csv(index=False).encode())
        h.update(f.tail(1000).to_csv(index=False).encode())
    return h.hexdigest()[:12]


def new_version(fingerprint: str) -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + fingerprint


def save(artifacts: Path, version: str, models: dict, meta: dict, champion: bool) -> Path:
    d = artifacts / "models" / version
    d.mkdir(parents=True, exist_ok=True)
    for name, m in models.items():
        m.booster_.save_model(str(d / f"{name}.txt"))
    (d / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    reg_path = artifacts / "registry.json"
    reg = json.loads(reg_path.read_text()) if reg_path.exists() else {"versions": [], "champion": None}
    reg["versions"].append({"version": version, "created_at": meta.get("created_at"),
                            "method": meta.get("method"), "gate_passed": meta.get("gate_passed"),
                            "wape_all": meta.get("wape_all")})
    if champion:
        reg["champion"] = version
    reg_path.write_text(json.dumps(reg, indent=2))
    _mlflow(version, meta)
    return d


def champion(artifacts: Path) -> str | None:
    p = artifacts / "registry.json"
    return json.loads(p.read_text()).get("champion") if p.exists() else None


def _mlflow(version: str, meta: dict) -> None:
    if os.environ.get("GRI_MLFLOW") != "1":
        return
    try:
        import mlflow
    except ImportError:
        log.info("MLflow not installed; registry is file-based only")
        return
    mlflow.set_experiment("gri-d1-occupancy")
    with mlflow.start_run(run_name=version):
        mlflow.log_params({k: v for k, v in meta.get("params", {}).items()})
        for k, v in (meta.get("metrics") or {}).items():
            if isinstance(v, (int, float)):
                mlflow.log_metric(k, v)
        mlflow.set_tags({"method": meta.get("method"), "as_of": meta.get("as_of")})
