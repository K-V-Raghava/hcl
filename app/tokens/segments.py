# Assign each member with ledger history to one dashboard segment.
from datetime import date, timedelta
from sqlite3 import Connection
from statistics import mean

from numpy import quantile

from app.schemas import Segment


_ACTIONS = {
    "Active": "Offer inventory suited to their usual travel pattern.",
    "Hoarders": "Send a reminder to use tokens before expiry.",
    "Drifting": "Send a win-back offer.",
    "Dormant": "Monitor balances for breakage.",
}


def segments(conn: Connection, as_of: date) -> list[Segment]:
    """Summarize member groups by activity recency, redemption recency and wallet balance.
    Rules run in order Dormant (365+ days quiet), Drifting (180-365), Hoarders, then Active, so each wallet gets one.
    Activity ignores automatic expiry rows: a token expiring is something that happens to a member, not something they do."""
    wallets = conn.execute("""
        SELECT SUM(amount), MAX(ts) FILTER (WHERE type != 'expire'), MAX(ts) FILTER (WHERE type = 'redeem')
        FROM token_tx WHERE ts < ? GROUP BY member_id
    """, (as_of.isoformat(),)).fetchall()
    balances: dict[str, list[int]] = {name: [] for name in _ACTIONS}
    top_quartile = quantile([row[0] for row in wallets], 0.75) if wallets else 0
    drifting_cutoff = (as_of - timedelta(days=180)).isoformat()
    dormant_cutoff = (as_of - timedelta(days=365)).isoformat()

    for balance, last_activity, last_redemption in wallets:
        if last_activity < dormant_cutoff:
            name = "Dormant"
        elif last_activity < drifting_cutoff:
            name = "Drifting"
        elif balance >= top_quartile and (last_redemption is None or last_redemption < drifting_cutoff):
            name = "Hoarders"  # active, but sitting on a large balance without redeeming
        else:
            name = "Active"
        balances[name].append(balance)

    return [
        Segment(
            name=name,
            members=len(wallet_balances),
            share=len(wallet_balances) / len(wallets) if wallets else 0.0,
            avg_balance_rt=mean(wallet_balances) if wallet_balances else 0.0,
            action=_ACTIONS[name],
        )
        for name, wallet_balances in balances.items()
    ]
