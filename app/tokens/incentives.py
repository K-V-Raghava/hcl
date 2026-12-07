"""Build snapshot-safe member features and budgeted Resort Token offers.
The campaign is read-only. Its output is a recommendation for the token team."""
from calendar import monthrange
from collections import Counter
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import date, timedelta
from math import ceil, exp, isfinite
from sqlite3 import Connection
from typing import Literal

from numpy import quantile
from pydantic import BaseModel
from sklearn.ensemble import IsolationForest

from app.config import settings
from app.tokens.anomaly import _member_days
from app.tokens.fraud import _scan

SegmentName = Literal["Active", "Hoarders", "Drifting", "Dormant"]
OfferType = Literal["bonus_tokens", "expiry_nudge", "token_sale_bundle"]
MIN_GRANT_RT = 100
MAX_GRANT_RT = 1_000
REVIEW_ABOVE_RT = 750
SPEND_PROXY_USD = 75.0  # Assumed non-token contribution per completed stay.
UPLIFT: dict[SegmentName, float] = {"Active": 0.04, "Hoarders": 0.03, "Drifting": 0.12, "Dormant": 0.01}

# Every completed stay in the synthetic ledger posts a booking-linked earn at checkout.
_WALLET_FEATURES = """
    SELECT m.member_id, m.joined_at, m.tier, m.dues_current,
        COALESCE(SUM(t.amount), 0) AS balance_rt,
        MAX(t.ts) FILTER (WHERE t.type != 'expire') AS last_wallet_activity,
        MAX(t.ts) FILTER (WHERE t.type = 'redeem') AS last_redemption,
        MAX(t.ts) FILTER (WHERE t.type = 'redeem' OR (t.type = 'earn' AND t.booking_id IS NOT NULL))
            AS last_stay_or_redemption,
        COUNT(DISTINCT t.booking_id) FILTER (WHERE t.type = 'earn' AND t.ts >= :trailing) AS stays,
        COUNT(*) FILTER (WHERE t.type = 'redeem' AND t.ts >= :trailing) AS redemptions,
        COUNT(*) FILTER (WHERE t.type = 'purchase' AND t.ts >= :trailing) AS purchases,
        COALESCE(SUM(t.amount) FILTER (WHERE t.type = 'purchase' AND t.ts >= :trailing), 0) AS purchased_rt,
        COALESCE(SUM(t.amount) FILTER (WHERE t.amount > 0 AND t.ts >= :first_credit
            AND t.ts < :later_credit), 0) AS due_credits,
        COALESCE(SUM(t.amount) FILTER (WHERE t.amount > 0 AND t.ts >= :later_credit), 0) AS later_credits
    FROM members AS m
    LEFT JOIN token_tx AS t ON t.member_id = m.member_id AND t.ts < :cutoff
    WHERE m.joined_at < :cutoff
    GROUP BY m.member_id
    ORDER BY m.member_id
"""


@dataclass(frozen=True)
class MemberFeatures:
    """Snapshot inputs and fraud signals for one member."""

    member_id: str
    recency_days: int | None
    stays_12m: int
    redemptions_12m: int
    purchases_12m: int
    purchased_rt_12m: int
    balance_rt: int
    expiring_rt_90d: int
    tenure_days: int
    tier: str | None
    dues_current: bool | None
    segment: SegmentName
    fraud_alerts_90d: int = 0
    anomaly_rank: int | None = None


class IncentiveOffer(BaseModel):
    """One actionable offer with its explanation, maximum bonus and review requirement."""

    member_id: str
    segment: SegmentName
    offer_type: OfferType
    churn_probability: float
    expected_value_per_cost: float | None
    grant_rt: int
    buy_rt: int = 0
    bonus_percent: int = 0
    reason: str
    expiring_rt_90d: int
    expiry_nudge: str
    requires_analyst_review: bool


class IncentivePlan(BaseModel):
    """Campaign totals and ranked recommendations for a single monthly budget."""

    as_of: date
    float_rt: int
    budget_rt: int
    reserved_rt: int
    analyst_review_rt: int
    excluded_members: int
    blocked_candidate_rt: int
    withheld_rt: int
    selected_count: int
    offers: list[IncentiveOffer]


def _segment(
    balance: int, last_activity: str | None, last_redemption: str | None,
    top_quartile: float, drifting: str, dormant: str,
) -> SegmentName:
    """Apply the dashboard's segment rules to an individual wallet.
    A member with no activity is dormant until a ledger event arrives."""
    if last_activity is None or last_activity < dormant:
        return "Dormant"
    if last_activity < drifting:
        return "Drifting"
    if balance >= top_quartile and (last_redemption is None or last_redemption < drifting):
        return "Hoarders"
    return "Active"


def _fraud_signals(conn: Connection, as_of: date) -> tuple[Counter[str], dict[str, int]]:
    """Count rule cases and rank members by their most unusual recent ledger day.
    Use uncapped rule demand and the dashboard forest's features and seed."""
    start = as_of - timedelta(days=90)
    cases = _scan(conn, start, as_of - timedelta(days=1), as_of)
    alerts = Counter(case.member_id for day in cases.values() for case in day)
    days = _member_days(conn, start, as_of)
    if days.empty:
        return alerts, {}
    forest = IsolationForest(random_state=42, contamination="auto").fit(days)
    daily_scores = -forest.score_samples(days)
    peak_score: dict[str, float] = {}
    for (member_id, _), score in zip(days.index, daily_scores, strict=True):
        peak_score[member_id] = max(peak_score.get(member_id, 0.0), float(score))
    ranked = sorted(peak_score, key=lambda member_id: (-peak_score[member_id], member_id))
    return alerts, {member_id: rank for rank, member_id in enumerate(ranked, 1)}


def member_features(conn: Connection, as_of: date) -> list[MemberFeatures]:
    """Compute twelve-month activity and lifetime balances using only events before midnight.
    Outstanding FIFO tokens come from the newest credits, so expiry needs only three sums."""
    prior_year = as_of.year - 1
    trailing = as_of.replace(year=prior_year, day=min(as_of.day, monthrange(prior_year, as_of.month)[1]))
    expiry_start = as_of - timedelta(days=365)
    rows = conn.execute(_WALLET_FEATURES, {
        "cutoff": as_of.isoformat(), "trailing": trailing.isoformat(),
        "first_credit": expiry_start.isoformat(),
        "later_credit": (expiry_start + timedelta(days=90)).isoformat(),
    }).fetchall()
    wallet_balances = [row[4] for row in rows if row[5] is not None or row[4] != 0]
    top_quartile = float(quantile(wallet_balances, 0.75)) if wallet_balances else 0.0
    drifting = (as_of - timedelta(days=180)).isoformat()
    dormant = expiry_start.isoformat()
    alerts, ranks = _fraud_signals(conn, as_of)
    current_profile = as_of == settings.as_of

    features = []
    for (member, joined, tier, dues, balance, last_activity, last_redemption, last_stay_or_redeem,
         stays, redemptions, purchases, purchased_rt, due_credits, later_credits) in rows:
        recency = (as_of - date.fromisoformat(last_stay_or_redeem[:10])).days if last_stay_or_redeem else None
        features.append(MemberFeatures(
            member_id=member, recency_days=recency, stays_12m=stays, redemptions_12m=redemptions,
            purchases_12m=purchases, purchased_rt_12m=purchased_rt, balance_rt=balance,
            expiring_rt_90d=min(due_credits, max(0, balance - later_credits)),
            tenure_days=(as_of - date.fromisoformat(joined[:10])).days,
            tier=tier if current_profile else None, dues_current=bool(dues) if current_profile else None,
            segment=_segment(balance, last_activity, last_redemption, top_quartile, drifting, dormant),
            fraud_alerts_90d=alerts[member], anomaly_rank=ranks.get(member),
        ))
    return features


def churn_score(member: MemberFeatures) -> float:
    """Estimate six-month churn from recency and low stay, redemption and purchase frequency.
    Fixed weights keep ranking explainable and permit an out-of-time backtest without fitting."""
    recency = member.recency_days if member.recency_days is not None else member.tenure_days
    log_odds = (-4.0 + min(recency, 730) / 100
                + 0.35 * max(0, 3 - member.stays_12m)
                + 0.18 * max(0, 2 - member.redemptions_12m)
                + 0.35 * (member.purchases_12m == 0))
    return 1 / (1 + exp(-log_odds))


def blocked_members(features: list[MemberFeatures], evaluation_exclusions: Set[str] = frozenset()) -> set[str]:
    """Exclude recent rule alerts, the highest-risk 1% and any evaluation-only holdouts.
    The top percentile uses distinct members with a recent anomaly score."""
    top_rank = ceil(sum(member.anomaly_rank is not None for member in features) / 100)
    return {
        member.member_id for member in features
        if member.member_id in evaluation_exclusions or member.fraud_alerts_90d > 0
        or (member.anomaly_rank is not None and member.anomaly_rank <= top_rank)
    }


def _candidate(member: MemberFeatures, cost: float) -> IncentiveOffer | None:
    """Turn member activity into a single offer with a clearly bounded bonus.
    Reminders are free and regular funded offers require evidence of prior stays."""
    grant = buy = percent = 0
    if member.segment == "Hoarders" and member.expiring_rt_90d > 0:
        offer_type: OfferType = "expiry_nudge"
        reason = "A large balance is due to expire soon. Remind the member to redeem it."
    elif member.segment == "Active" and member.stays_12m >= 2 and member.purchases_12m >= 3:
        offer_type = "token_sale_bundle"
        percent = 15 if member.purchases_12m >= 4 else 10
        average_buy = member.purchased_rt_12m / member.purchases_12m
        # Round to a 100-RT purchase step and enforce the minimum and maximum bonus.
        hundreds = min(MAX_GRANT_RT // percent, max(ceil(MIN_GRANT_RT / percent), round(average_buy / 100)))
        buy, grant = 100 * hundreds, percent * hundreds
        reason = f"{member.purchases_12m} purchases in 12 months. Buy {buy:,} RT and get a {percent}% bonus."
    elif (member.segment == "Active" and member.stays_12m >= 2
          or member.segment == "Drifting" and member.stays_12m >= 1):
        offer_type = "bonus_tokens"
        win_back = member.segment == "Drifting"
        grant = min(MAX_GRANT_RT, MIN_GRANT_RT + 100 * member.stays_12m + 200 * win_back)
        reason = (f"{member.stays_12m} stays in 12 months. "
                  + ("Offer a bonus to win the member back." if win_back else "Reward repeat stays."))
    else:
        return None

    probability = churn_score(member)
    value = probability * UPLIFT[member.segment] * member.stays_12m * SPEND_PROXY_USD
    expiring = member.expiring_rt_90d
    nudge = f"Use {expiring:,} RT before they expire in the next 90 days." if expiring else (
        "No RT are due to expire in the next 90 days."
    )
    return IncentiveOffer(
        member_id=member.member_id, segment=member.segment, offer_type=offer_type,
        churn_probability=probability, expected_value_per_cost=value / (grant * cost) if grant else None,
        grant_rt=grant, buy_rt=buy, bonus_percent=percent, reason=reason, expiring_rt_90d=expiring,
        expiry_nudge=nudge, requires_analyst_review=grant > REVIEW_ABOVE_RT,
    )


def _fit_budget(offers: list[IncentiveOffer], budget_rt: int, blocked: Set[str]) -> list[IncentiveOffer]:
    """Walk the ranked offers and reserve each full bonus that fits.
    Skipping an expensive offer leaves the balance available for smaller ones."""
    selected = []
    for offer in offers:
        if offer.member_id not in blocked and offer.grant_rt <= budget_rt:
            selected.append(offer)
            budget_rt -= offer.grant_rt
    return selected


def allocate_incentives(
    features: list[MemberFeatures], as_of: date, *, budget_rt: int | None = None,
    evaluation_exclusions: Set[str] = frozenset(),
) -> IncentivePlan:
    """Rank budgeted offers by incremental value per bonus cost and append free reminders.
    A same-budget unguarded pass measures how many RT would have reached flagged wallets."""
    float_rt = sum(member.balance_rt for member in features)
    budget = max(0, float_rt // 100) if budget_rt is None else budget_rt
    cost = settings.cost_per_rt_usd
    if budget < 0 or not isfinite(cost) or cost <= 0:
        raise ValueError("Campaign budget must be nonnegative and RT cost must be positive and finite.")

    blocked = blocked_members(features, evaluation_exclusions)
    candidates = [offer for member in features if (offer := _candidate(member, cost)) is not None]
    candidates.sort(key=lambda offer: (
        offer.grant_rt == 0, -(offer.expected_value_per_cost or 0.0), -offer.expiring_rt_90d, offer.member_id,
    ))
    unguarded = _fit_budget(candidates, budget, frozenset())
    selected = _fit_budget(candidates, budget, blocked)
    return IncentivePlan(
        as_of=as_of, float_rt=float_rt, budget_rt=budget, reserved_rt=sum(offer.grant_rt for offer in selected),
        analyst_review_rt=sum(offer.grant_rt for offer in selected if offer.requires_analyst_review),
        excluded_members=len(blocked),
        blocked_candidate_rt=sum(offer.grant_rt for offer in candidates if offer.member_id in blocked),
        withheld_rt=sum(offer.grant_rt for offer in unguarded if offer.member_id in blocked),
        selected_count=len(selected), offers=selected,
    )


def incentives(conn: Connection, as_of: date, *, budget_rt: int | None = None) -> IncentivePlan:
    """Build one production campaign plan from the read-only snapshot.
    Only observed rule alerts and anomaly ranks are available to this entry point."""
    return allocate_incentives(member_features(conn, as_of), as_of, budget_rt=budget_rt)
