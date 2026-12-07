"""Verify snapshot features, guarded allocations and the cached incentives API.
All SQLite fixtures live under pytest's temporary directories."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from sqlite3 import SQLITE_DENY, SQLITE_OK, SQLITE_READ, Connection

import pytest
from fastapi.testclient import TestClient

from app import main as api
from app.config import settings
from app.data.generate import generate
from app.db import connect, init_db
from app.tokens.incentives import (
    IncentivePlan, MemberFeatures, allocate_incentives, churn_score, member_features,
)


@pytest.fixture(scope="module")
def synthetic_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate the standard synthetic cohort once for the integration tests.
    API reads use a new read-only connection to this path."""
    path = tmp_path_factory.mktemp("incentives") / "gri.db"
    generate(path)
    return path


def _member(member: int, **changes: object) -> MemberFeatures:
    """Build an ordinary active member whose inputs a test can vary.
    Keep scenarios small enough to calculate grants and withheld RT by hand."""
    base = MemberFeatures(
        member_id=f"M-{member:04d}", recency_days=110, stays_12m=3, redemptions_12m=2,
        purchases_12m=2, purchased_rt_12m=2_000, balance_rt=2_000, expiring_rt_90d=0,
        tenure_days=730, tier="Silver", dues_current=True, segment="Active",
    )
    return replace(base, **changes)


def test_features_use_ledger_cutoffs_and_fifo(tmp_path: Path) -> None:
    """Exclude snapshot-day events and partner earns from historical activity.
    Two issue dates straddle the 90-day expiry boundary after FIFO consumption."""
    path = tmp_path / "ledger.db"
    with closing(connect(path)) as conn, conn:
        init_db(conn)
        conn.execute("""
            INSERT INTO members (member_id, name, email, home_region, tier, joined_at, dues_current)
            VALUES (?, 'Test Member', 'member@example.test', 'California', 'Gold', '2025-11-01', 0)
        """, ("M-0001",))
        postings = [
            ("2025-12-01T00:00:00", "purchase", 500, None),
            ("2026-02-28T14:00:00", "purchase", 800, None),
            ("2026-03-01T00:00:00", "purchase", 300, None),
            ("2026-07-01T10:00:00", "redeem", -600, "B-000001"),
            ("2026-10-15T11:00:00", "earn", 40, "B-000001"),
            ("2026-11-29T11:00:00", "earn", 100, None),
            ("2026-12-01T00:00:00", "purchase", 60_000, None),
            ("2026-12-01T11:00:00", "earn", 80, "B-000002"),
        ]
        conn.executemany("""
            INSERT INTO token_tx (tx_id, member_id, ts, type, amount, booking_id, device_id, channel)
            VALUES (?, 'M-0001', ?, ?, ?, ?, 'usual', 'app')
        """, [(f"T-{i:08d}", *posting) for i, posting in enumerate(postings, 1)])

    with closing(connect(path, readonly=True)) as conn:
        current, = member_features(conn, settings.as_of)
        historical, = member_features(conn, date(2026, 3, 1))
    assert (current.stays_12m, current.redemptions_12m, current.purchases_12m) == (1, 1, 3)
    assert (current.balance_rt, current.purchased_rt_12m, current.expiring_rt_90d) == (1_140, 1_600, 700)
    assert current.recency_days == 47
    assert current.tier == "Gold" and current.dues_current is False
    assert historical.purchased_rt_12m == 1_300 and historical.recency_days is None
    assert historical.tier is None and historical.dues_current is None


@pytest.mark.parametrize("budget", [0, 99, 455, 1_350, 4_000])
def test_grants_fit_budget_and_guard_excludes_flagged_members(budget: int) -> None:
    """Exercise all offer types and reserve large grants for analyst review.
    Exclude recent alerts, the first anomaly rank and an evaluation-only member."""
    features = [
        _member(1, segment="Drifting", stays_12m=5, fraud_alerts_90d=1),
        _member(2, purchases_12m=4, purchased_rt_12m=4_000, anomaly_rank=1),
        _member(3),
        _member(4, stays_12m=12, anomaly_rank=2),
        _member(5, segment="Hoarders", expiring_rt_90d=400),
        _member(6, purchases_12m=5, purchased_rt_12m=2_500),
        _member(7, segment="Drifting", stays_12m=1),
    ]
    plan = allocate_incentives(features, settings.as_of, budget_rt=budget, evaluation_exclusions={"M-0003"})
    assert plan.excluded_members == 3
    assert plan.blocked_candidate_rt == 800 + 150 + 400
    assert plan.reserved_rt == sum(offer.grant_rt for offer in plan.offers) <= budget
    assert not {offer.member_id for offer in plan.offers} & {"M-0001", "M-0002", "M-0003"}
    assert all(offer.grant_rt == 0 or 100 <= offer.grant_rt <= 1_000 for offer in plan.offers)
    assert all(offer.requires_analyst_review == (offer.grant_rt > 750) for offer in plan.offers)
    assert all(offer.reason and offer.expiry_nudge for offer in plan.offers)
    reminder = next(offer for offer in plan.offers if offer.offer_type == "expiry_nudge")
    assert reminder.grant_rt == 0 and reminder.expiring_rt_90d == 400
    if budget == 4_000:
        assert plan.withheld_rt == 800 + 150 + 400
        assert plan.analyst_review_rt == 1_000
        sale = next(offer for offer in plan.offers if offer.offer_type == "token_sale_bundle")
        assert (sale.buy_rt, sale.bonus_percent, sale.grant_rt) == (700, 15, 105)


def test_scores_are_deterministic_and_ordered_by_risk() -> None:
    """Check repeatability and higher risk after a longer lapse.
    Profile and fraud fields do not affect the churn score."""
    member = _member(1)
    unchanged = replace(member, tier="Gold", dues_current=False, fraud_alerts_90d=4, anomaly_rank=1)
    scores = [churn_score(member), churn_score(unchanged), churn_score(replace(member, recency_days=240))]
    assert 0 < scores[0] == scores[1] < scores[2] < 1


def test_incentives_api_caches_per_budget_and_uses_worker(
    synthetic_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serve a read-only campaign in a worker and reuse it across result limits.
    Distinct budgets compute independently and invalid parameters use the API error contract."""
    async def scratch_conn() -> api._ConnectionFactory:
        """Provide a fresh connection to the synthetic test DB.
        The worker opens and closes the read-only connection."""
        return lambda: closing(connect(synthetic_db, readonly=True))

    real_incentives = api.incentives
    called: list[int | None] = []

    def capture(conn: Connection, as_of: date, *, budget_rt: int | None) -> IncentivePlan:
        """Verify the route runs blocking analytics on a worker thread.
        Record budgets to distinguish cache hits and misses."""
        def deny_truth(action: int, table: str | None, *_: str | None) -> int:
            """Make any attempted fixture-label read fail in this serving test.
            Observed-only policy decisions must still succeed."""
            return SQLITE_DENY if action == SQLITE_READ and table == "fraud_truth" else SQLITE_OK

        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        called.append(budget_rt)
        conn.set_authorizer(deny_truth)
        return real_incentives(conn, as_of, budget_rt=budget_rt)

    monkeypatch.setenv("WARM_CACHE", "false")
    monkeypatch.setitem(api.app.dependency_overrides, api.get_conn, scratch_conn)
    monkeypatch.setattr(api, "_analytics_cache", {})
    monkeypatch.setattr(api, "incentives", capture)
    with TestClient(api.app) as client:
        first = client.get("/tokens/incentives")
        narrow = client.get("/tokens/incentives", params={"limit": 1})
        free = client.get("/tokens/incentives", params={"budget_rt": 0, "limit": 5})
        assert client.get("/tokens/incentives", params={"limit": 501}).status_code == 400
        assert client.get("/tokens/incentives", params={"budget_rt": -1}).status_code == 400

    assert first.status_code == narrow.status_code == free.status_code == 200
    full, one, zero = (IncentivePlan.model_validate(reply.json()) for reply in (first, narrow, free))
    assert len(full.offers) == min(50, full.selected_count)
    assert full.budget_rt == full.float_rt // 100
    assert full.reserved_rt == one.reserved_rt and one.offers == full.offers[:1]
    assert zero.budget_rt == zero.reserved_rt == 0
    assert zero.offers and all(offer.offer_type == "expiry_nudge" for offer in zero.offers)
    assert called == [None, 0]
