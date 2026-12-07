"""Measure the health of the token analytics batch and the workload it sends to analysts."""
from datetime import date, timedelta
from math import log
from sqlite3 import Connection
from statistics import mean
from typing import Literal

from pydantic import BaseModel

from app.config import settings
from app.observability import Tracer
from app.tokens.breakage import cohort_breakage
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import _review_queue, _scan
from app.tokens.metrics import compute_kpis
from app.tokens.segments import segments
from app.tokens.summary import summary


class HealthReport(BaseModel):
    """Snapshot of batch runtimes, alert workload, fixture precision and mix drift."""

    as_of: date
    batch_runtime_ms: dict[str, float]
    analyst_capacity: int
    detected_cases_per_day: dict[date, int]
    alerts_per_day: dict[date, int]
    mean_alerts_per_day: float
    max_alerts_per_day: int
    days_at_capacity: int
    fixture_precision: float | None
    fixture_true_positives: int
    fixture_alerts_evaluated: int
    precision_label: Literal["fixture precision (planted cases)"] = "fixture precision (planted cases)"
    transaction_mix_last_30_days: dict[str, float]
    transaction_mix_prior_90_days: dict[str, float]
    transaction_mix_psi: float | None
    transaction_mix_drift: bool
    warnings: list[str]


def _psi(current: dict[str, float], baseline: dict[str, float]) -> float:
    """Calculate the Population Stability Index across two transaction mixes.
    Use a small positive floor for empty bins so the logarithm stays finite."""
    epsilon = 1e-6
    index = 0.0
    for kind in sorted(current.keys() | baseline.keys()):
        recent = current.get(kind, 0.0) or epsilon
        prior = baseline.get(kind, 0.0) or epsilon
        index += (recent - prior) * log(recent / prior)
    return index


def _transaction_mixes(
    conn: Connection, recent_start: date, as_of: date,
) -> tuple[dict[str, float], dict[str, float]]:
    """Return per-type shares for the recent window and the 90 days before it.
    Read both windows using the ledger's covering index on transaction type and timestamp."""
    baseline_start = recent_start - timedelta(days=90)
    rows = conn.execute("""
        WITH types(kind) AS (VALUES ('purchase'), ('earn'), ('redeem'), ('transfer_out'),
                                   ('transfer_in'), ('refund'), ('expire'), ('fee'))
        SELECT types.kind,
               COUNT(*) FILTER (WHERE tx.ts >= :recent_start),
               COUNT(*) FILTER (WHERE tx.ts < :recent_start)
        FROM types LEFT JOIN token_tx AS tx
            ON tx.type = types.kind AND tx.ts >= :baseline_start AND tx.ts < :cutoff
        GROUP BY types.kind
        ORDER BY types.kind
    """, {"recent_start": recent_start.isoformat(), "baseline_start": baseline_start.isoformat(),
          "cutoff": as_of.isoformat()}).fetchall()
    recent_total = sum(recent for _, recent, _ in rows)
    baseline_total = sum(prior for _, _, prior in rows)
    return (
        {kind: recent / recent_total if recent_total else 0.0 for kind, recent, _ in rows},
        {kind: prior / baseline_total if baseline_total else 0.0 for kind, _, prior in rows},
    )


def token_health(conn: Connection, as_of: date) -> HealthReport:
    """Time the analytics batch and measure 30 days of alert workload and precision.
    Compare recent ledger traffic with the preceding 90 days to flag mix drift."""
    start = as_of - timedelta(days=30)
    end = as_of - timedelta(days=1)
    capacity = settings.analyst_capacity
    tracer = Tracer()
    for operation in (compute_kpis, forecast_redemptions, segments, summary, cohort_breakage):
        with tracer.stage(operation.__name__):
            operation(conn, as_of)
    with tracer.stage("alerts_by_day"):
        demand = _scan(conn, start, end, as_of)
        queues = {day: _review_queue(cases, capacity) for day, cases in demand.items()}

    days = [start + timedelta(days=offset) for offset in range(30)]
    detected = {day: len(demand.get(day, [])) for day in days}
    daily_counts = {day: len(queues.get(day, [])) for day in days}
    at_capacity = sum(count == capacity for count in daily_counts.values()) if capacity > 0 else 0
    queued = {(alert.member_id, alert.case_date.isoformat()) for queue in queues.values() for alert in queue}
    first_case = min((day for _, day in queued), default=start.isoformat())
    truth = {tuple(row) for row in conn.execute("""
        SELECT DISTINCT case_member_id, case_date FROM fraud_truth
        WHERE case_date >= ? AND case_date < ?
    """, (first_case, as_of.isoformat()))}
    hits = len(queued & truth)
    precision = hits / len(queued) if queued else None
    recent, baseline = _transaction_mixes(conn, start, as_of)
    psi = _psi(recent, baseline) if any(recent.values()) and any(baseline.values()) else None
    drift = psi is not None and psi > 0.2

    warnings = []
    if at_capacity:
        warnings.append(f"The analyst queue reached capacity on {at_capacity} of the last 30 days.")
    if capacity <= 0:
        warnings.append("The analyst queue has no configured review slots.")
    if precision is None:
        warnings.append("No alerts were available to check against planted cases.")
    elif precision < 1:
        warnings.append("Some alerts did not match a planted case.")
    if psi is None:
        warnings.append("Transaction mix drift is unavailable because one window had no transactions.")
    elif drift:
        warnings.append("The recent mix of transaction types changed substantially from the prior 90 days.")

    return HealthReport(
        as_of=as_of, batch_runtime_ms=tracer.stage_ms, analyst_capacity=capacity,
        detected_cases_per_day=detected, alerts_per_day=daily_counts, mean_alerts_per_day=mean(daily_counts.values()),
        max_alerts_per_day=max(daily_counts.values()), days_at_capacity=at_capacity,
        fixture_precision=precision, fixture_true_positives=hits, fixture_alerts_evaluated=len(queued),
        transaction_mix_last_30_days=recent,
        transaction_mix_prior_90_days=baseline, transaction_mix_psi=psi,
        transaction_mix_drift=drift, warnings=warnings,
    )
