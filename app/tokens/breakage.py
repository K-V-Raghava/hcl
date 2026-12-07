"""Attribute expired Resort Tokens to issuance cohorts for the breakage report."""
from collections import Counter, deque
from collections.abc import Iterable
from datetime import date, timedelta
from itertools import groupby
from operator import itemgetter
from sqlite3 import Connection

from pydantic import BaseModel

from app.config import settings

_TOKEN_LIFE_DAYS = 365
# The estimate uses the latest closed cohorts: the ledger starts empty in Dec 2023, so FIFO spending
# consumes the earliest cohorts first and makes them look low (5% vs ~42% for recent ones).
_RECENT_COHORTS = 6


class BreakageCohort(BaseModel):
    """Issued and expired RT for one calendar month of issuance."""

    month: str
    issued_rt: int
    expired_rt: int
    breakage_rate: float
    closed: bool


class BreakageReport(BaseModel):
    """Observed cohort breakage and an estimate based on mature cohorts."""

    as_of: date
    cohorts: list[BreakageCohort]
    float_rt: int
    closed_cohort_breakage_rate: float | None  # all closed cohorts, shown for transparency
    recent_breakage_rate: float | None  # realised rate for the last six closed cohorts
    estimated_future_breakage_rt: int | None  # expected expiry of the current float
    denominator: str = "gross wallet credits (including transfers-in and positive refunds)"
    method: str = "FIFO balances by issuance month, weighted by expiry among same-age RT in the last six closed cohorts."


def _weighted_rate(cohorts: list[BreakageCohort]) -> float | None:
    """Expired over issued RT across cohorts, so big months count more; None when nothing was issued.
    e.g. cohorts (100 issued, 20 expired) and (300, 200) give 220 / 400 = 0.55."""
    issued = sum(cohort.issued_rt for cohort in cohorts)
    return sum(cohort.expired_rt for cohort in cohorts) / issued if issued else None


def _month_index(day: date) -> int:
    """Number calendar months consecutively across year boundaries.
    Subtract two indices to align issuance cohorts at the same age in months."""
    return day.year * 12 + day.month


def _survival_estimate(conn: Connection, as_of: date, recent: list[BreakageCohort]) -> int | None:
    """Weight current FIFO balances by later expiry among comparable historical balances.
    Match calendar-month age and day of month, counting only RT already issued and still on hand."""
    if not recent:
        return None
    training = {_month_index(date.fromisoformat(c.month + "-01")) for c in recent}
    balances: Counter[int] = Counter()
    # A historical slice has one issue day, one exit age and one fate (spent or expired).
    history: list[tuple[int, tuple[int, int], int, bool]] = []
    rows = conn.execute("""
        SELECT member_id, ts, type, amount FROM token_tx WHERE ts < ?
        ORDER BY member_id, ts, (type = 'expire') DESC, tx_id
    """, (as_of.isoformat(),))
    for _, wallet_rows in groupby(rows, key=itemgetter(0)):
        wallet: deque[tuple[date, int]] = deque()
        for _, ts, kind, amount in wallet_rows:
            day = date.fromisoformat(ts[:10])
            if amount > 0:
                wallet.append((day, amount))
                continue
            while amount < 0:
                if not wallet:
                    return None  # Incomplete wallet history cannot support FIFO attribution.
                issued, remaining = wallet.popleft()
                used = min(-amount, remaining)
                month = _month_index(issued)
                if month in training:
                    exit_age = (_month_index(day) - month, day.day)
                    history.append((issued.day, exit_age, used, kind == "expire"))
                if used < remaining:
                    wallet.appendleft((issued, remaining - used))
                amount += used
        for issued, remaining in wallet:
            balances[_month_index(issued)] += remaining

    estimate = 0.0
    for month, balance in balances.items():
        age = (_month_index(as_of) - month, as_of.day)
        survived = expired = 0
        for issue_day, exit_age, amount, did_expire in history:
            # Snapshots are midnight-exclusive. Both spending and expiry on that day are still ahead.
            if (0, issue_day) < age <= exit_age:
                survived += amount
                if did_expire:
                    expired += amount
        if not survived:
            return None  # No comparable historical RT for this outstanding balance.
        estimate += balance * expired / survived
    return round(estimate)


def cohort_breakage(conn: Connection, as_of: date) -> BreakageReport:
    """Calculate realised expiry rates and estimate future expiry of outstanding RT.
    Trace expiry postings back exactly 365 days to identify their issuance cohorts."""
    cutoff = as_of.isoformat()
    monthly = conn.execute("""
        SELECT SUBSTR(CASE WHEN amount > 0 THEN ts ELSE DATE(ts, :offset) END, 1, 7) AS month,
               SUM(amount) FILTER (WHERE amount > 0) AS issued_rt,
               COALESCE(SUM(-amount) FILTER (WHERE type = 'expire'), 0) AS expired_rt,
               MAX(ts) FILTER (WHERE amount > 0) AS last_credit
        FROM token_tx
        WHERE ts < :cutoff AND (amount > 0 OR type = 'expire')
        GROUP BY month
        HAVING issued_rt > 0
        ORDER BY month
    """, {"cutoff": cutoff, "offset": f"-{_TOKEN_LIFE_DAYS} days"})
    cohorts = [
        BreakageCohort(
            month=month, issued_rt=issued, expired_rt=expired, breakage_rate=expired / issued,
            closed=date.fromisoformat(last_credit[:10]) + timedelta(days=_TOKEN_LIFE_DAYS) < as_of,
        )
        for month, issued, expired, last_credit in monthly
    ]
    float_rt = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM token_tx WHERE ts < ?", (cutoff,),
    ).fetchone()[0]
    closed = [cohort for cohort in cohorts if cohort.closed]
    recent = closed[-_RECENT_COHORTS:]
    return BreakageReport(
        as_of=as_of, cohorts=cohorts, float_rt=float_rt, closed_cohort_breakage_rate=_weighted_rate(closed),
        recent_breakage_rate=_weighted_rate(recent),
        estimated_future_breakage_rt=_survival_estimate(conn, as_of, recent),
    )


def breakage_backtest(conn: Connection, origins: Iterable[date]) -> dict[str, float | int | None]:
    """Compare both forecasts at historical origins with a full 365-day outcome window.
    Pool absolute RT errors over realised RT expiry, returning undefined WAPE for a zero denominator."""
    last_ts = conn.execute("SELECT MAX(ts) FROM token_tx WHERE ts < ?", (settings.as_of.isoformat(),)).fetchone()[0]
    covered_until = date.fromisoformat(last_ts[:10]) + timedelta(days=1) if last_ts else date.min
    count = actual_total = old_error = new_error = 0
    for origin in sorted(set(origins)):
        horizon = origin + timedelta(days=_TOKEN_LIFE_DAYS)
        if horizon > covered_until:
            continue
        report = cohort_breakage(conn, origin)
        rate = report.recent_breakage_rate
        if rate is None or report.estimated_future_breakage_rt is None:
            continue
        old = round(sum(max(0.0, c.issued_rt * rate - c.expired_rt) for c in report.cohorts if not c.closed))
        # Every expiry in this interval traces to a credit strictly before the origin.
        actual = conn.execute("""
            SELECT COALESCE(-SUM(amount), 0) FROM token_tx WHERE type = 'expire' AND ts >= ? AND ts < ?
        """, (origin.isoformat(), horizon.isoformat())).fetchone()[0]
        count += 1
        actual_total += actual
        old_error += abs(old - actual)
        new_error += abs(report.estimated_future_breakage_rt - actual)
    return {"origins_evaluated": count, "actual_expired_rt": actual_total,
            "old_wape": old_error / actual_total if actual_total else None,
            "new_wape": new_error / actual_total if actual_total else None}
