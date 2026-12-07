"""Rank unusual member-days for report-only review using IsolationForest."""
from datetime import date, timedelta
from itertools import groupby
from operator import itemgetter
from sqlite3 import Connection

import numpy as np
import pandas as pd
from pydantic import BaseModel
from sklearn.ensemble import IsolationForest


_WINDOW_DAYS = 90
_FEATURE_LABELS = (
    ("debit_count", "Debit transactions"),
    ("debit_rt", "Debited RT"),
    ("distinct_devices", "Distinct devices"),
    ("new_device", "First use of an additional device (1 = yes)"),
    ("days_since_activity", "Days since previous activity"),
    ("refund_count", "Refund transactions"),
    ("transfer_count", "Transfer transactions"),
)


class AnomalyAlert(BaseModel):
    """One member-day with its anomaly score and largest feature deviations."""

    member_id: str
    case_date: date
    score: float  # Higher scores indicate more unusual member-days.
    reasons: list[str]
    method: str = "Retrospective exploration only. IsolationForest fits and scores the same window (90 days by default)."


def _member_days(conn: Connection, start: date, as_of: date) -> pd.DataFrame:
    """Build one feature row per ledger-active member-day inside the window.
    Stream earlier history to establish each member's device and activity baseline."""
    transactions = conn.execute("""
        SELECT member_id, SUBSTR(ts, 1, 10), type, amount, device_id
        FROM token_tx WHERE ts < ? ORDER BY member_id, ts, tx_id
    """, (as_of.isoformat(),))
    features = []
    start_day = start.isoformat()
    # One pass over the ordered ledger; retain one member's devices plus the window's feature rows.
    for member, member_rows in groupby(transactions, key=itemgetter(0)):
        seen_devices: set[str] = set()
        previous_day: str | None = None
        for day, day_rows in groupby(member_rows, key=itemgetter(1)):
            if day < start_day:
                seen_devices.update(row[4] for row in day_rows)
            else:
                devices: set[str] = set()
                debit_count = debit_rt = new_device = refunds = transfers = 0
                for _, _, kind, amount, device in day_rows:
                    new_device |= bool(seen_devices) and device not in seen_devices
                    seen_devices.add(device)
                    devices.add(device)
                    if amount < 0:
                        debit_count += 1
                        debit_rt -= amount
                    refunds += kind == "refund"
                    transfers += kind in {"transfer_in", "transfer_out"}

                case_date = date.fromisoformat(day)
                gap = (case_date - date.fromisoformat(previous_day)).days if previous_day else 0
                features.append((member, case_date, debit_count, debit_rt, len(devices),
                                 new_device, gap, refunds, transfers))
            previous_day = day

    columns = ["member_id", "case_date", *(name for name, _ in _FEATURE_LABELS)]
    return pd.DataFrame(features, columns=columns).set_index(["member_id", "case_date"])


def anomalies(
    conn: Connection, as_of: date, top_n: int = 20, *, window_days: int = _WINDOW_DAYS,
) -> list[AnomalyAlert]:
    """Return up to top_n member-days ranked by unusual ledger behavior.
    Use deterministic ties and explain scores with the largest robust feature deviations."""
    if top_n <= 0 or window_days <= 0:
        return []
    features = _member_days(conn, as_of - timedelta(days=window_days), as_of)
    if features.empty:
        return []

    # Auto uses the forest's default offset without assuming a planted-case prevalence.
    # The report ranks raw scores, and top_n controls review volume.
    forest = IsolationForest(random_state=42, contamination="auto").fit(features)
    scores = -forest.score_samples(features)
    top_rows = np.argsort(-scores, kind="stable")[:top_n]

    median = features.median()
    deviations = (features.iloc[top_rows] - median).abs()
    mad = (features - median).abs().median()
    # Sparse count features can have zero MAD. Use their standard deviation as a fallback.
    scale = (1.4826 * mad).where(mad > 0, features.std(ddof=0)).replace(0, 1)
    departures = np.argsort(-(deviations / scale).to_numpy(), axis=1, kind="stable")
    medians = median.to_numpy()
    alerts = []
    for row, feature_order in zip(top_rows, departures, strict=True):
        member, case_date = features.index[row]
        values = features.iloc[row].to_numpy()
        reasons = [
            f"{_FEATURE_LABELS[i][1]}: {values[i]:g} (median {medians[i]:g})."
            for i in feature_order[:3]
        ]
        alerts.append(AnomalyAlert(member_id=member, case_date=case_date,
                                   score=float(scores[row]), reasons=reasons))
    return alerts


def anomaly_eval(conn: Connection, as_of: date, top_n: int = 20) -> dict[str, int | float | None]:
    """Compare the ranked report with unique planted member-days in its 90-day window.
    Measure recall for tuned and held-out fixtures independently of the fraud rules."""
    alerts = anomalies(conn, as_of, top_n)
    predicted = {(alert.member_id, alert.case_date.isoformat()) for alert in alerts}
    truth: dict[int, set[tuple[str, str]]] = {0: set(), 1: set()}
    for member, day, is_holdout in conn.execute("""
        SELECT case_member_id, case_date, is_holdout
        FROM fraud_truth WHERE case_date >= ? AND case_date < ?
    """, ((as_of - timedelta(days=_WINDOW_DAYS)).isoformat(), as_of.isoformat())):
        truth[is_holdout].add((member, day))

    matched = len(predicted & (truth[0] | truth[1]))
    tuned_hits = len(predicted & truth[0])
    holdout_hits = len(predicted & truth[1])
    return {
        "top_n": top_n,
        "alerts": len(alerts),
        "matched_alerts": matched,
        "precision_at_top_n": matched / len(alerts) if alerts else None,
        "recall_tuned": tuned_hits / len(truth[0]) if truth[0] else None,
        "recall_holdout": holdout_hits / len(truth[1]) if truth[1] else None,
        "tuned_hits": tuned_hits,
        "tuned_cases": len(truth[0]),
        "holdout_hits": holdout_hits,
        "holdout_cases": len(truth[1]),
    }
