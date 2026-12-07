# Calculate ledger balances and dashboard KPIs as of a snapshot date.
from calendar import monthrange
from datetime import date, timedelta
from heapq import nlargest
from sqlite3 import Connection

from app.config import settings
from app.schemas import TokenKPIs


NET_REDEEMED_SQL = """
    CASE WHEN tx.type = 'redeem' THEN -tx.amount
         WHEN tx.type = 'refund' AND tx.amount > 0 AND original.type = 'redeem'
         THEN -tx.amount ELSE 0 END
"""


def member_balances(conn: Connection, as_of: date) -> dict[str, int]:
    """Return the signed ledger balance for each member with history.
    The sum of these balances is the outstanding token float."""
    return dict(conn.execute("""
        SELECT member_id, SUM(amount) FROM token_tx
        WHERE ts < ? GROUP BY member_id
    """, (as_of.isoformat(),)))


def compute_kpis(conn: Connection, as_of: date) -> TokenKPIs:
    """Compute outstanding float, estimated exposure and recent token flows.
    Use calendar boundaries for last month and a trailing year for ratios."""
    this_month = as_of.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    prior_year = as_of.year - 1
    trailing_start = as_of.replace(
        year=prior_year, day=min(as_of.day, monthrange(prior_year, as_of.month)[1])
    )
    last_redeemed, redeemed, issued, earned = conn.execute(f"""
        WITH flows AS (
            SELECT tx.ts, {NET_REDEEMED_SQL} AS redeemed,
                   CASE WHEN tx.type IN ('purchase', 'earn') THEN tx.amount
                        WHEN tx.type = 'refund' AND tx.amount < 0 AND original.type = 'purchase'
                        THEN tx.amount ELSE 0 END AS issued,
                   CASE WHEN tx.type = 'earn' THEN tx.amount ELSE 0 END AS earned
            FROM token_tx AS tx
            LEFT JOIN token_tx AS original
                ON tx.type = 'refund' AND tx.ref_tx_id = original.tx_id AND original.ts < :end
            WHERE tx.type IN ('purchase', 'earn', 'redeem', 'refund')
              AND tx.ts >= :trailing_start AND tx.ts < :end
        )
        SELECT COALESCE(SUM(redeemed) FILTER (WHERE ts >= :last_month AND ts < :this_month), 0),
               COALESCE(SUM(redeemed), 0), COALESCE(SUM(issued), 0), COALESCE(SUM(earned), 0)
        FROM flows
    """, {
        "end": as_of.isoformat(),
        "trailing_start": trailing_start.isoformat(),
        "last_month": last_month.isoformat(),
        "this_month": this_month.isoformat(),
    }).fetchone()

    balances = member_balances(conn, as_of).values()
    float_rt = sum(balances)
    return TokenKPIs(
        as_of=as_of,
        float_rt=float_rt,
        # BR9: fulfillment exposure is an estimate based on a configured unit cost.
        est_exposure_usd=float_rt * settings.cost_per_rt_usd,
        redemptions_last_month_rt=last_redeemed,
        redemption_rate=redeemed / issued if issued else None,
        earn_burn_ratio=earned / redeemed if redeemed else None,
        top10_concentration=sum(nlargest(10, balances)) / float_rt if float_rt else None,
    )
