"""Backtest token churn and compare three incentive policies on the synthetic GRI snapshot.
Run as a module to save a deterministic JSON report under evaluation/results."""
import json
import logging
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from random import Random
from sqlite3 import Connection
from statistics import mean
from typing import NamedTuple

from sklearn.metrics import roc_auc_score

from app.config import settings
from app.db import connect
from app.tokens.incentives import (
    MAX_GRANT_RT, MIN_GRANT_RT, SPEND_PROXY_USD, UPLIFT, MemberFeatures,
    allocate_incentives, blocked_members, churn_score, member_features,
)

_LOG = logging.getLogger(__name__)
_ORIGIN = date(2025, 12, 1)
_OUTCOME_END = date(2026, 6, 1)
_SEEDS = tuple(range(1, 33))
_SALE_TAKE_UP = 0.25
_SALE_PRICE_USD = 0.02
_FULL_UPLIFT_AT_RT = 300
_REPORT_PATH = Path(__file__).resolve().parent / "results" / "incentives_report.json"


class _Action(NamedTuple):
    """One simulated campaign action and its effect if the member receives it."""

    uplift: float
    bonus_rt: int
    buy_rt: int = 0


def backtest(conn: Connection) -> dict:
    """Score the December 2025 cohort and check out-of-time six-month churn labels.
    The recency comparator uses the same cohort, outcome window and ID tie-break."""
    features = member_features(conn, _ORIGIN)
    retained = {row[0] for row in conn.execute("""
        SELECT DISTINCT member_id FROM token_tx
        WHERE type IN ('redeem', 'earn') AND ts >= ? AND ts < ?
          AND (type = 'redeem' OR booking_id IS NOT NULL)
    """, (_ORIGIN.isoformat(), _OUTCOME_END.isoformat()))}
    labels = [member.member_id not in retained for member in features]
    churned = sum(labels)
    top_count = (len(features) + 9) // 10
    missing_recency = max((member.recency_days or 0 for member in features), default=0) + 1
    scores = {
        "churn_score": [churn_score(member) for member in features],
        "recency_only": [
            member.recency_days if member.recency_days is not None else missing_recency for member in features
        ],
    }
    result = {}
    for method, values in scores.items():
        ranked = sorted(range(len(values)), key=lambda i: (-values[i], features[i].member_id))
        result[method] = {
            "auc": float(roc_auc_score(labels, values)) if 0 < churned < len(labels) else None,
            "precision_at_top_10_pct": sum(labels[i] for i in ranked[:top_count]) / top_count if top_count else None,
        }
    return {
        "feature_date": _ORIGIN.isoformat(), "outcome_end_exclusive": _OUTCOME_END.isoformat(),
        "members": len(features), "churned": churned, "top_10_pct_count": top_count, **result,
    }


def _bonus_uplift(member: MemberFeatures, bonus_rt: int) -> float:
    """Apply the same size response to personalized and blanket bonuses.
    Scale linearly up to the nominal segment uplift at 300 RT."""
    return UPLIFT[member.segment] * min(1, bonus_rt / _FULL_UPLIFT_AT_RT)


def _outcomes(
    features: list[MemberFeatures], baseline: list[float], retention_draws: list[float], sale_draws: list[float],
    actions: dict[str, _Action], withheld_rt: int,
) -> dict[str, int | float | None]:
    """Apply one policy to paired draws and price its token and retention outcomes.
    Charge the full RT fulfillment exposure on paid and promotional issuance."""
    retained = additional = bonus_rt = sold_rt = 0
    contribution = 0.0
    for member, probability, retention_draw, sale_draw in zip(
        features, baseline, retention_draws, sale_draws, strict=True,
    ):
        uplift = 0.0
        action = actions.get(member.member_id)
        if action and (not action.buy_rt or sale_draw < _SALE_TAKE_UP):
            uplift = action.uplift
            bonus_rt += action.bonus_rt
            sold_rt += action.buy_rt
        kept = retention_draw < min(1.0, probability + uplift)
        retained += kept
        if kept and retention_draw >= probability:
            additional += 1
            contribution += member.stays_12m * SPEND_PROXY_USD / 2

    revenue = sold_rt * _SALE_PRICE_USD
    exposure = (bonus_rt + sold_rt) * settings.cost_per_rt_usd
    return {
        "retained_members": retained,
        "retention_rate": retained / len(features) if features else 0.0,
        "additional_retained": additional,
        "token_sale_revenue_usd": revenue,
        "issued_bonus_rt": bonus_rt,
        "issued_paid_rt": sold_rt,
        "added_liability_rt": bonus_rt + sold_rt,
        "added_liability_usd": exposure,
        "retention_contribution_usd": contribution,
        "roi": (contribution + revenue - exposure) / exposure if exposure else None,
        "withheld_rt": withheld_rt,
    }


def _summary(runs: list[dict[str, int | float | None]]) -> dict:
    """Summarize each metric with its mean and observed seed range.
    Leave ROI undefined for policies with no issuance cost."""
    result = {}
    for key in runs[0]:
        values = [run[key] for run in runs if run[key] is not None]
        result[key] = {"mean": round(mean(values), 6), "min": round(min(values), 6),
                       "max": round(max(values), 6)} if values else {"mean": None, "min": None, "max": None}
    return result


def simulate(conn: Connection, as_of: date) -> dict:
    """Compare no offers, a uniform bonus and the guarded personalized plan.
    Randomize blanket recipients uniformly and pair all policies on the same member-level draws."""
    features = member_features(conn, as_of)
    planted = {row[0] for row in conn.execute("SELECT DISTINCT case_member_id FROM fraud_truth")}
    blocked = blocked_members(features, planted)
    plan = allocate_incentives(features, as_of, evaluation_exclusions=planted)
    by_id = {member.member_id: member for member in features}
    personalized = {}
    for offer in plan.offers:
        if offer.requires_analyst_review:
            continue  # Pending analyst decisions do not issue tokens.
        uplift = (_bonus_uplift(by_id[offer.member_id], offer.grant_rt) if offer.grant_rt
                  else UPLIFT[offer.segment])
        personalized[offer.member_id] = _Action(uplift, offer.grant_rt, offer.buy_rt)

    baseline = [1 - churn_score(member) for member in features]
    uniform_rt = max(MIN_GRANT_RT, min(MAX_GRANT_RT, plan.budget_rt // max(len(features), 1)))
    uniform_slots = plan.budget_rt // uniform_rt
    runs: dict[str, list[dict[str, int | float | None]]] = {
        "no_incentives": [], "blanket_bonus": [], "personalized": [],
    }
    for seed in _SEEDS:
        rng = Random(seed)
        retention_draws = [rng.random() for _ in features]
        sale_draws = [rng.random() for _ in features]
        ranking = rng.sample(features, len(features))
        eligible = [member for member in ranking if member.member_id not in blocked]
        blanket = {
            member.member_id: _Action(_bonus_uplift(member, uniform_rt), uniform_rt)
            for member in eligible[:uniform_slots]
        }
        blanket_withheld = uniform_rt * sum(member.member_id in blocked for member in ranking[:uniform_slots])
        for policy, actions, withheld in (
            ("no_incentives", {}, 0), ("blanket_bonus", blanket, blanket_withheld),
            ("personalized", personalized, plan.withheld_rt),
        ):
            runs[policy].append(_outcomes(features, baseline, retention_draws, sale_draws, actions, withheld))

    return {
        "as_of": as_of.isoformat(), "members": len(features), "seeds": list(_SEEDS),
        "float_rt": plan.float_rt, "budget_rt": plan.budget_rt, "blanket_bonus_rt": uniform_rt,
        "personalized_reserved_rt": plan.reserved_rt, "analyst_review_rt": plan.analyst_review_rt,
        "personalized_blocked_candidate_rt": plan.blocked_candidate_rt,
        "personalized_offer_counts": dict(Counter(offer.offer_type for offer in plan.offers)),
        "excluded_members": len(blocked), "excluded_by_observed_signals": len(blocked_members(features)),
        "assumptions": {
            "full_uplift_by_segment": UPLIFT, "full_uplift_at_bonus_rt": _FULL_UPLIFT_AT_RT,
            "sale_take_up": _SALE_TAKE_UP, "sale_price_usd_per_rt": _SALE_PRICE_USD,
            "fulfillment_cost_usd_per_rt": settings.cost_per_rt_usd,
            "non_token_contribution_usd_per_stay": SPEND_PROXY_USD,
            "baseline_retention_probability": "1 minus the fixed churn score",
        },
        "policies": {policy: _summary(policy_runs) for policy, policy_runs in runs.items()},
    }


def main() -> None:
    """Read the configured synthetic database and write the reproducible report.
    Keep the report free of identifiers and runtime-dependent values."""
    logging.basicConfig(level=logging.INFO)
    with closing(connect(readonly=True)) as conn:
        report = {"synthetic": True, "backtest": backtest(conn), "simulation": simulate(conn, settings.as_of)}
    _REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    _REPORT_PATH.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    _LOG.info("Wrote token incentives report to %s", _REPORT_PATH)


if __name__ == "__main__":
    main()
