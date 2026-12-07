"""Store fitted boosters, training metadata and the local gate decision in one bundle."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)


def data_fingerprint(*frames: pd.DataFrame) -> str:
    """Hash every input row and column for model provenance.
    Hashes stream through SHA-256 so an interior booking change alters the version."""
    h = hashlib.sha256()
    for f in frames:
        h.update(json.dumps(f.columns.tolist()).encode())
        h.update(pd.util.hash_pandas_object(f, index=False).to_numpy().tobytes())
    return h.hexdigest()[:12]


def new_version(fingerprint: str) -> str:
    """Build a run identifier from UTC and the input fingerprint.
    Microseconds keep independent batch outputs in separate directories."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f") + "-" + fingerprint


def save(artifacts: Path, version: str, models: dict, meta: dict, champion: bool) -> Path:
    """Write boosters, metadata and a registry entry in the candidate directory.
    The serving pointer changes only after all artifacts have been written."""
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
    """Read the accepted model version for a single artifact bundle.
    An unapproved candidate has no champion."""
    p = artifacts / "registry.json"
    return json.loads(p.read_text()).get("champion") if p.exists() else None


def _mlflow(version: str, meta: dict) -> None:
    """Optionally mirror metadata into a separately configured MLflow experiment.
    Offline runs use the local registry without importing MLflow."""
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
