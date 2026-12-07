"""Verify token extras against the synthetic ledger and small boundary fixtures."""
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from sqlite3 import Connection

import pytest

from app.config import settings
from app.data.generate import generate
from app.db import connect, init_db
from app.tokens import health
from app.tokens.anomaly import _member_days, anomalies, anomaly_eval
from app.tokens.breakage import breakage_backtest, cohort_breakage
from app.tokens.fraud import alerts_by_day, fraud_alerts
from app.tokens.health import _psi, token_health


AS_OF = date(2026, 12, 1)


@pytest.fixture(scope="module")
def synthetic_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Connection]:
    """Build the seed-42 demo ledger once in a temporary directory.
    All analytics tests read it through a read-only connection."""
    path = tmp_path_factory.mktemp("token_extras") / "gri.db"
    generate(path)
    with closing(connect(path, readonly=True)) as conn:
        yield conn


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Connection]:
    """Start a temporary ledger with one member for boundary cases.
    Load the production schema so tiny fixtures follow the same contracts."""
    with closing(connect(tmp_path / "ledger.db")) as conn:
        init_db(conn)
        conn.execute("""
            INSERT INTO members (member_id, name, email, home_region, tier, joined_at, dues_current)
            VALUES ('M-0001', 'Test Member', 'member@example.test', 'California', 'Member', '2023-12-01', 1)
        """)
        yield conn


def _post(conn: Connection, events: list[tuple[str, str, int, str]]) -> None:
    """Post signed events with stable transaction IDs in a tiny fixture.
    Each event gives the timestamp, type, signed RT and device."""
    conn.executemany("""
        INSERT INTO token_tx (tx_id, member_id, ts, type, amount, device_id, channel)
        VALUES (?, 'M-0001', ?, ?, ?, ?, 'app')
    """, [(f"T-{i:08d}", *event) for i, event in enumerate(events, 1)])


def test_daily_queues_match_and_keep_the_highest_ranked(synthetic_db: Connection) -> None:
    """Compare the batched and one-day entry points on several dates.
    Verify a smaller capacity keeps the same prefix of every daily queue."""
    start, end = date(2026, 9, 1), AS_OF - timedelta(days=1)
    queues = alerts_by_day(synthetic_db, start, end)
    dates = dict(synthetic_db.execute("SELECT tx_id, SUBSTR(ts, 1, 10) FROM token_tx"))
    for day, alerts in queues.items():
        assert all(max(dates[tx] for tx in a.evidence_tx_ids) == day.isoformat() for a in alerts)
    shifted_day = next(day for day, alerts in queues.items() if any(a.case_date < day for a in alerts))
    for day in (start, shifted_day, date(2026, 9, 3), date(2026, 11, 29), end):
        assert queues.get(day, []) == fraud_alerts(synthetic_db, day)
    demo = queues[end][0]
    planted = synthetic_db.execute("""
        SELECT tx_id FROM fraud_truth WHERE case_member_id = ? AND case_date = ? ORDER BY tx_id
    """, ("M-0009", end.isoformat()))
    assert (demo.member_id, demo.case_date, demo.reasons) == ("M-0009", end, ["VELOCITY_BURST"])
    assert len(demo.evidence_tx_ids) == 5
    assert demo.evidence_tx_ids == [row[0] for row in planted]
    assert any(len(alerts) > 1 for alerts in queues.values())
    limited = alerts_by_day(synthetic_db, start, end, limit=1)
    assert limited == {day: alerts[:1] for day, alerts in queues.items()}
    assert alerts_by_day(synthetic_db, start, end, limit=0) == {}


def test_breakage_reconciles_with_ledger(synthetic_db: Connection) -> None:
    """Reconcile all synthetic expiries and ensure cohort rates are bounded.
    Check the fixture's expected month boundary and weighted closed rate."""
    report = cohort_breakage(synthetic_db, AS_OF)
    expired, float_rt = synthetic_db.execute("""
        SELECT SUM(-amount) FILTER (WHERE type = 'expire'), SUM(amount)
        FROM token_tx WHERE ts < ?
    """, (AS_OF.isoformat(),)).fetchone()
    assert sum(cohort.expired_rt for cohort in report.cohorts) == expired
    assert report.float_rt == float_rt
    assert all(0 <= cohort.breakage_rate <= 1 for cohort in report.cohorts)
    assert all(cohort.closed == (cohort.month <= "2025-11") for cohort in report.cohorts)
    closed = [cohort for cohort in report.cohorts if cohort.closed]
    rate = sum(cohort.expired_rt for cohort in closed) / sum(cohort.issued_rt for cohort in closed)
    assert report.closed_cohort_breakage_rate == pytest.approx(rate)
    recent = closed[-6:]
    recent_rate = sum(c.expired_rt for c in recent) / sum(c.issued_rt for c in recent)
    assert report.recent_breakage_rate == pytest.approx(recent_rate)
    assert 0 < report.estimated_future_breakage_rt < float_rt
    assert "gross wallet credits" in report.denominator


def test_breakage_weights_unspent_fifo_credits(ledger: Connection) -> None:
    """Of 40 historical RT outstanding at one month, 20 eventually expired.
    FIFO spending leaves 40 RT in the new January cohort and zero in December, so expect 20 RT."""
    _post(ledger, [
        ("2024-01-05T00:00:00", "purchase", 100, "usual"),
        ("2024-01-10T00:00:00", "redeem", -60, "usual"),
        ("2024-03-01T00:00:00", "fee", -20, "usual"),
        ("2025-01-04T00:00:00", "expire", -20, "usual"),
        ("2025-12-10T00:00:00", "purchase", 100, "usual"),
        ("2026-01-10T00:00:00", "transfer_in", 30, "usual"),
        ("2026-01-11T00:00:00", "refund", 70, "usual"),
        ("2026-01-12T00:00:00", "redeem", -160, "usual"),
    ])
    report = cohort_breakage(ledger, date(2026, 2, 1))
    assert report.recent_breakage_rate == 0.2
    assert (report.float_rt, report.estimated_future_breakage_rt) == (40, 20)


def test_breakage_backtest_uses_only_complete_origins(synthetic_db: Connection) -> None:
    """Reproduce both WAPEs on seven fully observed monthly origins.
    Adding the current forecast cannot change the error measured on mature outcomes."""
    origins = [date(2025, month, 1) for month in range(6, 13)]
    result = breakage_backtest(synthetic_db, [*origins, AS_OF])
    assert result["origins_evaluated"] == 7 and result["actual_expired_rt"] == 8_820_863
    assert result["old_wape"] == pytest.approx(0.56147, abs=0.00001)
    assert result["new_wape"] == pytest.approx(0.24910, abs=0.00001)
    assert breakage_backtest(synthetic_db, [AS_OF])["new_wape"] is None


def test_breakage_uses_exact_expiry_across_a_leap_day(ledger: Connection) -> None:
    """Trace expiries back 365 days and keep a same-day expiry outside the cutoff.
    A February cohort closes as soon as its last actual issuance has expired."""
    _post(ledger, [
        ("2024-01-01T00:00:00", "purchase", 100, "usual"),
        ("2024-02-29T00:00:00", "earn", 300, "usual"),
        ("2024-03-01T00:00:00", "redeem", -80, "usual"),
        ("2024-03-02T00:00:00", "purchase", 500, "usual"),
        ("2024-12-31T00:00:00", "expire", -20, "usual"),
        ("2025-01-01T00:00:00", "redeem", -100, "usual"),
        ("2025-02-28T00:00:00", "expire", -200, "usual"),
    ])
    before = cohort_breakage(ledger, date(2025, 2, 28))
    assert [(c.month, c.issued_rt, c.expired_rt, c.closed) for c in before.cohorts] == [
        ("2024-01", 100, 20, True), ("2024-02", 300, 0, False), ("2024-03", 500, 0, False),
    ]
    assert before.closed_cohort_breakage_rate == pytest.approx(0.2)
    assert before.estimated_future_breakage_rt is None  # No January RT survived to age 12 months, day 28.
    after = cohort_breakage(ledger, date(2025, 3, 1))
    assert after.cohorts[1].closed
    assert after.cohorts[1].expired_rt == 200
    assert after.closed_cohort_breakage_rate == pytest.approx(0.55)
    assert after.estimated_future_breakage_rt == 500  # All 200 comparable same-age RT went on to expire.


def test_anomaly_features_use_earlier_device_and_activity_history(ledger: Connection) -> None:
    """Check feature signs, distinct devices and snapshot boundaries.
    Earlier history prevents the first observed device in the window from looking new."""
    _post(ledger, [
        ("2026-08-01T10:00:00", "purchase", 100, "usual"),
        ("2026-11-01T10:00:00", "transfer_out", -30, "usual"),
        ("2026-11-01T11:00:00", "fee", -10, "other"),
        ("2026-11-01T12:00:00", "transfer_in", 20, "other"),
        ("2026-11-20T10:00:00", "refund", 10, "other"),
        ("2026-12-01T00:00:00", "fee", -5, "future"),
    ])
    all_days = _member_days(ledger, date(2026, 8, 1), AS_OF)
    first_day = all_days.loc[("M-0001", date(2026, 8, 1))]
    assert (first_day["new_device"], first_day["days_since_activity"]) == (0, 0)
    recent = _member_days(ledger, date(2026, 11, 1), AS_OF)
    assert recent.to_records(index=False).tolist() == [
        (2, 40, 2, 1, 92, 0, 2), (0, 0, 1, 0, 19, 1, 0),
    ]


def test_anomaly_ranking_is_deterministic(synthetic_db: Connection) -> None:
    """Check descending scores, unique member-days and the report limit.
    The same ledger and snapshot produce the same reasons and ordering."""
    alerts = anomalies(synthetic_db, AS_OF, top_n=7)
    assert len(alerts) == len({(alert.member_id, alert.case_date) for alert in alerts}) == 7
    assert [alert.score for alert in alerts] == sorted((alert.score for alert in alerts), reverse=True)
    assert all(2 <= len(alert.reasons) <= 3 for alert in alerts)
    assert all("Retrospective" in alert.method and "same" in alert.method for alert in alerts)
    assert alerts == anomalies(synthetic_db, AS_OF, top_n=7)
    assert anomalies(synthetic_db, AS_OF, top_n=0) == []


def test_anomaly_eval_counts_unique_member_days(synthetic_db: Connection) -> None:
    """Check precision and recall against deduplicated truth in the model window.
    Several evidence transactions can belong to the same planted case."""
    report = anomaly_eval(synthetic_db, AS_OF)
    assert report["alerts"] == 20
    for is_holdout, split in [(0, "tuned"), (1, "holdout")]:
        total = synthetic_db.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT case_member_id, case_date FROM fraud_truth
                WHERE is_holdout = ? AND case_date >= ? AND case_date < ?
            )
        """, (is_holdout, (AS_OF - timedelta(days=90)).isoformat(), AS_OF.isoformat())).fetchone()[0]
        assert report[f"{split}_cases"] == total
        assert report[f"recall_{split}"] == pytest.approx(report[f"{split}_hits"] / total)
    assert report["matched_alerts"] == report["tuned_hits"] + report["holdout_hits"]
    assert report["precision_at_top_n"] == pytest.approx(report["matched_alerts"] / report["alerts"])


def test_psi_handles_identical_mixes_and_empty_bins() -> None:
    """An unchanged mix has zero PSI even with a zero-share transaction type.
    A transaction type appearing or disappearing gives finite positive drift."""
    mix = {"earn": 0.4, "redeem": 0.6, "fee": 0.0}
    assert _psi(mix, mix) == 0.0
    assert _psi(mix, {"fee": 1.0}) == pytest.approx(_psi({"fee": 1.0}, mix))
    assert 0.2 < _psi(mix, {"fee": 1.0}) < float("inf")


def test_health_reports_capacity_precision_and_mix(
    synthetic_db: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check runtime fields, fixture precision, mix shares and capacity totals.
    One review slot puts the fixture's final-day alert at capacity."""
    monkeypatch.setattr(health, "settings", replace(settings, analyst_capacity=1))
    report = token_health(synthetic_db, AS_OF)
    assert report.as_of == AS_OF
    assert set(report.batch_runtime_ms) == {
        "compute_kpis", "forecast_redemptions", "alerts_by_day", "segments", "summary", "cohort_breakage",
    }
    assert all(runtime >= 0 for runtime in report.batch_runtime_ms.values())
    assert report.analyst_capacity == report.days_at_capacity == report.max_alerts_per_day == 1
    assert report.alerts_per_day == {
        AS_OF - timedelta(days=days_ago): int(days_ago == 1) for days_ago in range(1, 31)
    }
    assert report.mean_alerts_per_day == pytest.approx(1 / 30)
    assert report.precision_label == "fixture precision (planted cases)"
    assert report.fixture_precision == 1.0
    assert report.fixture_true_positives == report.fixture_alerts_evaluated == 1
    assert report.detected_cases_per_day == report.alerts_per_day
    assert sum(report.transaction_mix_last_30_days.values()) == pytest.approx(1)
    assert sum(report.transaction_mix_prior_90_days.values()) == pytest.approx(1)
    assert 0 < report.transaction_mix_psi <= 0.2
    assert not report.transaction_mix_drift
    assert any("reached capacity" in warning for warning in report.warnings)


def test_health_honors_historical_cutoff(ledger: Connection) -> None:
    """Keep a new-device burn after a historical snapshot out of that day's queue.
    Also verify a material change in the transaction mix flags drift."""
    as_of = date(2026, 11, 21)
    _post(ledger, [
        ("2026-10-01T00:00:00", "purchase", 1_000, "usual"),
        ("2026-11-20T22:00:00", "earn", 1, "new"),
        ("2026-11-21T01:00:00", "redeem", -800, "new"),
    ])
    assert fraud_alerts(ledger, as_of - timedelta(days=1)) == []
    assert len(fraud_alerts(ledger, as_of)) == 1
    report = token_health(ledger, as_of)
    assert report.max_alerts_per_day == 0
    assert report.fixture_precision is None
    assert report.fixture_true_positives == report.fixture_alerts_evaluated == 0
    assert report.transaction_mix_last_30_days["earn"] == 1.0
    assert report.transaction_mix_prior_90_days["purchase"] == 1.0
    assert report.transaction_mix_drift


def test_health_counts_demand_and_matches_earlier_pattern_dates(
    ledger: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check a case delivered on the first night of the 30-day reporting window.
    Two pattern dates compete for one member slot, and the older case matches truth outside the window."""
    as_of = date(2026, 11, 21)
    delivery = as_of - timedelta(days=30)
    _post(ledger, [
        ("2026-10-01T00:00:00", "purchase", 1_000, "usual"),
        ("2026-10-21T22:00:00", "earn", 1, "new"),
        ("2026-10-22T01:00:00", "redeem", -800, "another"),
    ])
    ledger.execute("""
        INSERT INTO fraud_truth (tx_id, pattern, case_member_id, case_date)
        VALUES ('T-00000003', 'NEW_DEVICE_FAST_BURN', 'M-0001', '2026-10-21')
    """)
    report = token_health(ledger, as_of)
    assert report.fixture_true_positives == report.fixture_alerts_evaluated == 1
    assert report.detected_cases_per_day[delivery] == 2 and report.alerts_per_day[delivery] == 1
    monkeypatch.setattr(health, "settings", replace(settings, analyst_capacity=0))
    report = token_health(ledger, as_of)
    assert report.detected_cases_per_day[delivery] == 2 and report.alerts_per_day[delivery] == 0
    assert report.fixture_alerts_evaluated == 0 and report.fixture_precision is None
