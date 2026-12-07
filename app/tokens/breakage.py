"""Attribute expired Resort Tokens to issuance cohorts for the breakage report."""
from datetime import date, timedelta
from sqlite3 import Connection

from pydantic import BaseModel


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
    recent_breakage_rate: float | None  # the last six closed cohorts; drives the estimate
    estimated_future_breakage_rt: int | None  # open cohorts: issued x recent rate - already expired


def _weighted_rate(cohorts: list[BreakageCohort]) -> float | None:
    """Expired over issued RT across cohorts, so big months count more; None when nothing was issued.
    e.g. cohorts (100 issued, 20 expired) and (300, 200) give 220 / 400 = 0.55."""
    issued = sum(cohort.issued_rt for cohort in cohorts)
    return sum(cohort.expired_rt for cohort in cohorts) / issued if issued else None


def cohort_breakage(conn: Connection, as_of: date) -> BreakageReport:
    """Calculate breakage by issuance month and apply the closed-cohort rate to the float.
    Reconstruct issuance dates using the generator's exact 365-day expiry rule."""
    cutoff = as_of.isoformat()
    # Two ledger passes and one grouping by month; only O(months) rows leave SQLite.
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
    recent = _weighted_rate(closed[-_RECENT_COHORTS:])
    # The rate is a share of issued RT, so apply it to what each open cohort issued (not to the float),
    # minus what that cohort has already lost to expiry.
    estimate = None if recent is None else round(sum(
        max(0.0, cohort.issued_rt * recent - cohort.expired_rt) for cohort in cohorts if not cohort.closed))
    return BreakageReport(
        as_of=as_of, cohorts=cohorts, float_rt=float_rt, closed_cohort_breakage_rate=_weighted_rate(closed),
        recent_breakage_rate=recent, estimated_future_breakage_rt=estimate,
    )
