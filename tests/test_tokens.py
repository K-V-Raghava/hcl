# Exercise token analytics on hand-built ledgers in temporary SQLite databases.
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from sqlite3 import Connection

import pytest

from app.config import settings
from app.db import connect, init_db
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import alerts_by_day, fraud_alerts, scan
from app.tokens.metrics import compute_kpis, member_balances
from app.tokens.segments import segments
from app.tokens.summary import summary


AS_OF = date(2026, 12, 1)


class Ledger:
    def __init__(self, conn: Connection) -> None:
        """Hold the test database connection and the next transaction sequence.
        Each test starts with an independent empty ledger."""
        self.conn = conn
        self.next_tx = 1

    def post(
        self, member: int, ts: str, kind: str, amount: int, *,
        device: str = "usual", ref: str | None = None, counterparty: int | None = None,
    ) -> str:
        """Insert one signed ledger row and return the generated transaction ID.
        Tests reuse IDs to link reversals and verify alert evidence."""
        tx_id = f"T-{self.next_tx:08d}"
        self.next_tx += 1
        self.conn.execute("""
            INSERT INTO token_tx (tx_id, member_id, ts, type, amount, device_id, ref_tx_id, counterparty_id, channel)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'app')
        """, (tx_id, f"M-{member:04d}", ts, kind, amount, device, ref,
              f"M-{counterparty:04d}" if counterparty else None))
        return tx_id

    def transfer(self, sender: int, receiver: int, ts: str, amount: int) -> str:
        """Post both legs of a transfer with reciprocal references.
        Return the outflow ID because the ring rule uses outgoing legs."""
        incoming = f"T-{self.next_tx + 1:08d}"
        outgoing = self.post(sender, ts, "transfer_out", -amount, ref=incoming, counterparty=receiver)
        self.post(receiver, ts, "transfer_in", amount, ref=outgoing, counterparty=sender)
        return outgoing


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    """Create an empty temporary ledger with twelve eligible member records.
    Reuse the production schema while leaving the demo database untouched."""
    conn = connect(tmp_path / "tokens.db")
    init_db(conn)
    conn.executemany("""
        INSERT INTO members (member_id, name, email, home_region, tier, joined_at, dues_current)
        VALUES (?, 'Test Member', ?, 'California', 'Member', '2023-12-01', 1)
    """, [(f"M-{i:04d}", f"member{i}@example.test") for i in range(1, 13)])
    try:
        yield Ledger(conn)
    finally:
        conn.close()


def test_kpis_match_hand_calculation(ledger: Ledger) -> None:
    """Check linked refunds, transfer cancellation, time cutoffs, and KPI ratios.
    The lifetime balance total must also equal the sum of the wallets."""
    ledger.post(1, "2024-11-30T10:00:00", "purchase", 1_000)
    ledger.post(1, "2024-12-01T10:00:00", "redeem", -200)
    ledger.post(1, "2025-12-01T00:00:00", "earn", 300)
    purchase = ledger.post(1, "2026-01-05T10:00:00", "purchase", 500)
    ledger.post(1, "2026-01-06T10:00:00", "refund", -500, ref=purchase)
    ledger.post(2, "2026-03-05T10:00:00", "purchase", 400)
    ledger.post(2, "2026-09-15T10:00:00", "earn", 80)
    ledger.post(1, "2026-10-27T10:00:00", "redeem", -120)
    redeem = ledger.post(1, "2026-11-03T10:00:00", "redeem", -200)
    ledger.post(1, "2026-11-04T10:00:00", "refund", 200, ref=redeem)
    ledger.transfer(1, 2, "2026-11-10T10:00:00", 40)
    ledger.post(1, "2026-11-14T10:00:00", "expire", -20)
    ledger.post(2, "2026-11-15T10:00:00", "redeem", -60)
    ledger.post(2, "2026-11-15T10:01:00", "fee", -10)
    ledger.post(1, "2026-12-01T00:00:00", "purchase", 400)

    # Wallets: 1000-200+300+500-500-120-200+200-40-20=920, 400+80+40-60-10=450.
    # Float=1370; exposure=1370×configured RT cost ($13.70 at $0.01/RT); top ten=1370/1370.
    # November redeemed=200-200+60=60; trailing redeemed=120+60=180.
    # Trailing issued=300+500-500+400+80=780; trailing earned=300+80=380.
    kpis = compute_kpis(ledger.conn, AS_OF)
    balances = member_balances(ledger.conn, AS_OF)
    assert balances == {"M-0001": 920, "M-0002": 450}
    assert kpis.float_rt == sum(balances.values()) == 1_370
    assert kpis.est_exposure_usd == pytest.approx(1_370 * settings.cost_per_rt_usd)
    assert kpis.redemptions_last_month_rt == 60
    assert kpis.redemption_rate == pytest.approx(180 / 780)
    assert kpis.earn_burn_ratio == pytest.approx(380 / 180)
    assert kpis.top10_concentration == 1.0


def test_empty_kpis(ledger: Ledger) -> None:
    """Check KPI values when no rows fall inside the snapshot.
    Zero denominators yield undefined ratios."""
    kpis = compute_kpis(ledger.conn, AS_OF)
    assert (kpis.float_rt, kpis.redemptions_last_month_rt, kpis.est_exposure_usd) == (0, 0, 0)
    assert kpis.redemption_rate is kpis.earn_burn_ratio is kpis.top10_concentration is None


def test_concentration_uses_only_ten_wallets(ledger: Ledger) -> None:
    """Check concentration on a ledger with more than ten balances.
    The smallest wallet is excluded from the numerator."""
    for member in range(1, 12):
        ledger.post(member, "2026-10-01T01:00:00", "purchase", 100 * member)
    assert compute_kpis(ledger.conn, AS_OF).top10_concentration == pytest.approx(6_500 / 6_600)


def test_seasonal_forecast_and_backtest(ledger: Ledger) -> None:
    """Verify lag-12 projections and backtest error on 24 full months.
    A partial month is excluded from both history and the backtest."""
    ledger.post(1, "2024-01-01T00:00:00", "purchase", 20_000)
    for year in (2024, 2025):
        for month in range(1, 13):
            ledger.post(1, f"{year}-{month:02d}-10T10:00:00", "redeem", -100 * (month + year - 2024))
    ledger.post(1, "2026-01-10T10:00:00", "redeem", -900)
    result = forecast_redemptions(ledger.conn, date(2026, 1, 15))
    assert len(result.history) == 24
    assert result.history[-1].month == "2025-12"
    assert [(p.month, p.redeemed_rt) for p in result.projection] == [
        ("2026-01", 200), ("2026-02", 300), ("2026-03", 400),
    ]
    # Actuals 1100, 1200, 1300; seasonal errors 100 each; rolling mean errors 200 each.
    assert result.wape == pytest.approx(300 / 3_600)
    assert result.method == "seasonal-naive (backtest WAPE 0.08 vs trailing-mean 0.17)"


def test_short_forecast_includes_gaps_and_linked_refunds(ledger: Ledger) -> None:
    """Fill a missing month with zero and subtract linked redemption refunds.
    Short histories produce a trailing mean and have no seasonal backtest."""
    ledger.post(1, "2026-09-01T00:00:00", "purchase", 2_000)
    redeem = ledger.post(1, "2026-09-10T10:00:00", "redeem", -300)
    ledger.post(1, "2026-11-10T10:00:00", "redeem", -600)
    ledger.post(1, "2026-11-11T10:00:00", "refund", 300, ref=redeem)
    result = forecast_redemptions(ledger.conn, AS_OF)
    assert [(p.month, p.redeemed_rt) for p in result.history] == [
        ("2026-09", 300), ("2026-10", 0), ("2026-11", 300),
    ]
    assert [p.redeemed_rt for p in result.projection] == [200, 200, 200]
    assert result.wape is None and result.method == "trailing-mean"


def test_velocity_burst_crosses_midnight(ledger: Ledger) -> None:
    """Detect five debits in a rolling hour, even across midnight.
    The last debit establishes the case date and every debit is evidence."""
    ledger.post(1, "2026-11-01T10:00:00", "purchase", 1_200)
    times = ["20T23:55", "21T00:00", "21T00:13", "21T00:30", "21T00:55"]
    evidence = [ledger.post(1, f"2026-11-{ts}:00", "redeem", -200) for ts in times]
    day = date(2026, 11, 21)
    alert, = scan(ledger.conn, day - timedelta(days=1), day)
    assert alert.member_id == "M-0001" and alert.case_date == day
    assert alert.reasons == ["VELOCITY_BURST"] and alert.evidence_tx_ids == evidence


def test_new_device_fast_burn(ledger: Ledger) -> None:
    """Detect the 70% boundary across devices and the 24-hour boundary across days.
    Use the balance before the first new-device event and date the case there."""
    ledger.post(1, "2026-11-01T10:00:00", "purchase", 1_000)
    first_use = ledger.post(1, "2026-11-20T10:00:00", "purchase", 100, device="new")
    burn = ledger.post(1, "2026-11-21T10:00:00", "redeem", -700)
    day = date(2026, 11, 20)
    delivery = day + timedelta(days=1)
    assert fraud_alerts(ledger.conn, day) == []
    alert, = fraud_alerts(ledger.conn, delivery)
    assert alert.case_date == day
    assert alert.reasons == ["NEW_DEVICE_FAST_BURN"] and alert.evidence_tx_ids == [first_use, burn]
    assert alerts_by_day(ledger.conn, day, delivery) == {delivery: [alert]}


def test_dormant_reactivation(ledger: Ledger) -> None:
    """Detect a spend after exactly 180 days of inactivity and within 48 hours.
    Evidence starts with the reactivation and the debit uses its opening balance."""
    day = date(2026, 11, 20)
    previous = day - timedelta(days=180)
    ledger.post(1, f"{previous}T10:00:00", "purchase", 1_000)
    return_tx = ledger.post(1, f"{day}T10:00:00", "earn", 100)
    debit = ledger.post(1, "2026-11-22T10:00:00", "redeem", -600)
    delivery = day + timedelta(days=2)
    assert not fraud_alerts(ledger.conn, day)
    assert not fraud_alerts(ledger.conn, day + timedelta(days=1))
    alert, = fraud_alerts(ledger.conn, delivery)
    assert alert.case_date == day
    assert alert.reasons == ["DORMANT_REACTIVATION"] and alert.evidence_tx_ids == [return_tx, debit]
    assert alerts_by_day(ledger.conn, day, delivery) == {delivery: [alert]}


def test_later_debits_cannot_rewrite_an_observable_case(ledger: Ledger) -> None:
    """A first-night dormancy hit is final even when another reason qualifies the next day.
    Compare the one-day queues against the range scan with both nights in view."""
    day = date(2026, 11, 20)
    delivery = day + timedelta(days=1)
    ledger.post(1, "2026-04-01T08:00:00", "purchase", 1_000)
    opening = ledger.post(1, f"{day}T10:00:00", "earn", 100, device="new")
    burn = ledger.post(1, f"{day}T15:00:00", "redeem", -600)
    ledger.post(1, f"{delivery}T08:00:00", "redeem", -150)
    alert, = fraud_alerts(ledger.conn, day)
    assert alert.reasons == ["DORMANT_REACTIVATION"] and alert.evidence_tx_ids == [opening, burn]
    assert fraud_alerts(ledger.conn, delivery) == []
    assert alerts_by_day(ledger.conn, day, delivery) == {day: [alert]}


def test_purchase_refund_cycle(ledger: Ledger) -> None:
    """Detect three distinct linked purchases refunded within two days each.
    The fourteen-day window spans purchases and the third refund dates the case."""
    evidence = []
    for purchase_day, refund_day in [(6, 7), (12, 13), (20, 21)]:
        purchase = ledger.post(1, f"2026-11-{purchase_day:02d}T10:00:00", "purchase", 200)
        refund = ledger.post(1, f"2026-11-{refund_day:02d}T10:00:00", "refund", -200, ref=purchase)
        evidence.extend([purchase, refund])
    day = date(2026, 11, 21)
    assert fraud_alerts(ledger.conn, day - timedelta(days=1)) == []
    alert, = fraud_alerts(ledger.conn, day)
    assert alert.case_date == day
    assert alert.reasons == ["PURCHASE_REFUND_CYCLE"] and alert.evidence_tx_ids == evidence
    assert alerts_by_day(ledger.conn, date(2026, 11, 1), day) == {day: [alert]}


@pytest.mark.parametrize("size", [3, 4, 5])
def test_transfer_ring_alerts_every_member(ledger: Ledger, size: int) -> None:
    """Detect chronologically ordered directed rings of every supported length.
    All members share the closing date and outgoing-leg evidence only."""
    for member in range(1, size + 1):
        ledger.post(member, "2026-10-01T10:00:00", "purchase", 1_000)
    amounts = [500, 400, 600, 450, 550]
    evidence = [ledger.transfer(i + 1, (i + 1) % size + 1, f"2026-11-{20 + i}T10:00:00", amounts[i])
                for i in range(size)]
    day = date(2026, 11, 19 + size)
    alerts = fraud_alerts(ledger.conn, day)
    assert [alert.member_id for alert in alerts] == [f"M-{i:04d}" for i in range(1, size + 1)]
    assert all(alert.case_date == day and alert.reasons == ["TRANSFER_RING"]
               and alert.evidence_tx_ids == evidence for alert in alerts)


def test_credit_burst_is_benign(ledger: Ledger) -> None:
    """Verify that rapid credit activity leaves the review queue empty.
    A burst of purchases and earnings cannot satisfy debit velocity."""
    for minute in range(5):
        ledger.post(1, f"2026-11-20T10:0{minute}:00", "earn" if minute % 2 else "purchase", 500)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_two_member_transfer_is_benign(ledger: Ledger) -> None:
    """Verify that a family transfer and return leave the review queue empty.
    A cycle of two members fails the three-member minimum."""
    ledger.post(1, "2026-11-01T10:00:00", "purchase", 1_000)
    ledger.post(2, "2026-11-01T10:00:00", "purchase", 1_000)
    ledger.transfer(1, 2, "2026-11-20T10:00:00", 500)
    ledger.transfer(2, 1, "2026-11-20T11:00:00", 500)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_single_purchase_refund_is_benign(ledger: Ledger) -> None:
    """Verify that one promptly refunded purchase leaves the review queue empty.
    It contributes only one purchase to the repeat-refund rule."""
    purchase = ledger.post(1, "2026-11-20T09:00:00", "purchase", 900)
    ledger.post(1, "2026-11-20T10:00:00", "refund", -900, ref=purchase)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_large_redemption_on_known_device_is_benign(ledger: Ledger) -> None:
    """Verify that a large single redemption on the usual device is benign.
    The established device and recent activity rule out both burn windows."""
    ledger.post(1, "2026-11-01T10:00:00", "purchase", 1_000)
    ledger.post(1, "2026-11-20T10:00:00", "redeem", -900)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_small_redemption_on_new_device_is_benign(ledger: Ledger) -> None:
    """Verify that small spending on a new device leaves the queue empty.
    A redemption over 70% of the balance still needs to reach 500 RT."""
    ledger.post(1, "2026-11-01T10:00:00", "purchase", 500)
    ledger.post(1, "2026-11-20T10:00:00", "redeem", -400, device="new")
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_first_ever_device_is_benign(ledger: Ledger) -> None:
    """Verify that a brand-new member's first purchase-and-redeem trip is not a fast burn.
    Regression: the first device was once treated as new, flagging 588 ordinary members."""
    ledger.post(1, "2026-11-20T10:00:00", "purchase", 1_000)
    ledger.post(1, "2026-11-20T11:00:00", "redeem", -900)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_unordered_transfer_cycle_is_benign(ledger: Ledger) -> None:
    """Verify that a static cycle with no chronological traversal is benign.
    Each successive outgoing leg must occur after the preceding one."""
    for member in range(1, 4):
        ledger.post(member, "2026-11-01T10:00:00", "purchase", 1_000)
    ledger.transfer(1, 2, "2026-11-20T10:00:00", 500)
    ledger.transfer(2, 3, "2026-11-20T12:00:00", 500)
    ledger.transfer(3, 1, "2026-11-20T11:00:00", 500)
    assert fraud_alerts(ledger.conn, date(2026, 11, 20)) == []


def test_alert_combines_reasons_and_ranks_distinct_members(ledger: Ledger) -> None:
    """Verify combined scoring, capacity, risk ranking, and ID tie-breaking.
    A member with multiple hits still occupies a single slot."""
    day = date(2026, 11, 20)
    for member, debit in [(1, 210), (2, 245), (3, 245), (4, 240)]:
        ledger.post(member, "2026-11-01T10:00:00", "purchase", 1_300)
        device = "new" if member == 1 else "usual"
        for minute in range(5):
            ledger.post(member, f"{day}T10:0{minute}:00", "redeem", -debit, device=device)

    alerts = fraud_alerts(ledger.conn, day, limit=3)
    assert [alert.member_id for alert in alerts] == ["M-0001", "M-0002", "M-0003"]
    assert alerts[0].reasons == ["NEW_DEVICE_FAST_BURN", "VELOCITY_BURST"]
    assert alerts[0].score == pytest.approx(1 - (1 - 0.8) * (1 - 0.7))
    assert len(alerts[0].evidence_tx_ids) == 5
    assert len(scan(ledger.conn, day, day)) == 4
    assert fraud_alerts(ledger.conn, day, limit=0) == []


def test_segments_are_exclusive_and_cover_members_with_history(ledger: Ledger) -> None:
    """Verify the order and wallet summaries for all four segments.
    Recency decides Dormant (365+ days) and Drifting (180-365); a recent low-balance earner is Active."""
    ledger.post(1, "2026-11-01T01:00:00", "purchase", 1_500)
    ledger.post(1, "2026-11-01T01:10:00", "redeem", -200)
    ledger.post(2, "2026-11-02T01:00:00", "purchase", 2_000)
    ledger.post(3, "2026-03-01T01:00:00", "purchase", 100)
    ledger.post(4, "2025-11-15T01:00:00", "purchase", 600)
    ledger.post(5, "2026-11-02T01:00:00", "earn", 300)
    ledger.post(6, "2026-12-01T00:00:00", "purchase", 5_000)

    groups = {group.name: group for group in segments(ledger.conn, AS_OF)}
    assert {name: (group.members, group.avg_balance_rt) for name, group in groups.items()} == {
        "Active": (2, 800), "Hoarders": (1, 2_000), "Drifting": (1, 100), "Dormant": (1, 600),
    }
    assert sum(group.share for group in groups.values()) == pytest.approx(1.0)
    assert all(group.action for group in groups.values())


def test_expiry_is_not_member_activity(ledger: Ledger) -> None:
    """A wallet whose only recent row is an automatic expiry stays Dormant.
    Counting the expiry as activity would wrongly move quiet members into Drifting or Active."""
    ledger.post(1, "2025-06-01T01:00:00", "purchase", 500)
    ledger.post(1, "2026-06-01T01:00:00", "expire", -100)
    groups = {group.name: group.members for group in segments(ledger.conn, AS_OF)}
    assert groups["Dormant"] == 1 and groups["Drifting"] == 0


def test_summary_matches_kpis_forecast_and_snapshot_queue(ledger: Ledger) -> None:
    """Verify that every summary figure comes from the matching snapshot.
    A burn after as_of cannot count toward yesterday's queue in the summary."""
    snapshot = date(2026, 11, 22)
    day = snapshot - timedelta(days=1)
    ledger.post(1, "2026-10-01T01:00:00", "earn", 1_200)
    ledger.post(1, "2026-10-11T01:00:00", "redeem", -100)
    for minute in range(5):
        ledger.post(1, f"{day}T10:0{minute}:00", "redeem", -200)
    ledger.post(2, "2026-10-01T01:00:00", "purchase", 1_000)
    ledger.post(2, f"{day}T22:00:00", "earn", 1, device="new")
    ledger.post(2, f"{snapshot}T01:00:00", "redeem", -800)

    result = summary(ledger.conn, snapshot)
    kpis = compute_kpis(ledger.conn, snapshot)
    for key, value in kpis.model_dump(exclude={"as_of"}, exclude_none=True).items():
        assert result.numbers[key] == value
    result_forecast = forecast_redemptions(ledger.conn, snapshot)
    assert result.numbers["projected_redemptions_rt"] == sum(point.redeemed_rt for point in result_forecast.projection)
    assert result.numbers["alerts_yesterday"] == 1
    assert len(fraud_alerts(ledger.conn, day)) == result.numbers["alerts_yesterday"]
    assert "1,101 RT" in result.text and "300 RT" in result.text and result.mock is False
