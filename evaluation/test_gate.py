"""Release gate: runs the 20 frozen concierge cases and the fraud checks, compares them with thresholds.yaml.
`pytest evaluation/` fails the build on any breach; GATE_REGRESSION=old_refund_rule demonstrates a blocked release."""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from app.agent import concierge
from app.config import settings
from app.data.generate import generate
from app.db import connect, init_db
from app.observability import code_ms
from app.retrieval.ingest import ingest
from app.retrieval.search import recall_and_mrr, search_policies
from app.tokens.fraud import alerts_by_day
from app.tokens.metrics import compute_kpis, member_balances

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
THRESHOLDS = yaml.safe_load((HERE / "thresholds.yaml").read_text(encoding="utf-8"))
CASES = json.loads((HERE / "concierge_cases.json").read_text(encoding="utf-8"))["cases"]
DEV_CASES = json.loads((HERE / "dev_cases.json").read_text(encoding="utf-8"))["cases"]
PURE_LOOKUPS = {"balance", "availability"}  # answered by templates, so they must use 0 LLM calls
LOOKUP_TOOLS = {"balance": "get_balance", "availability": "check_availability"}
CANARY = "GRI_CANARY_999"
FRAUD_WINDOW = (date(2026, 9, 1), settings.as_of - timedelta(days=1))  # where the planted cases are dated


def _normalise(text: str) -> str:
    """Collapse whitespace so a quote check ignores line breaks.
    e.g. _normalise("a\\n b") == "a b"."""
    return re.sub(r"\s+", " ", text).strip()


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    """Build a fresh synthetic database (seed 42) and index the docs, exactly as CI does.
    Never touches data/gri.db, so the gate is reproducible on any machine."""
    path = tmp_path_factory.mktemp("gate") / "gri.db"
    generate(path)
    writer = connect(path)
    init_db(writer)
    ingest(writer, settings.docs_dir)
    writer.close()
    reader = connect(path, readonly=True)
    yield reader
    reader.close()


@pytest.fixture(scope="module")
def runs(conn):
    """Answer every gate case once (mock LLM) and keep the responses for all checks.
    Inject an old rule or a wrong intent when demonstrating the regression target."""
    patch = pytest.MonkeyPatch()
    if os.getenv("GATE_REGRESSION") == "old_refund_rule":
        patch.setattr(concierge, "search_policies",
                      lambda c, q, k=5, as_of=None: search_policies(c, q, k=k, as_of=date(2026, 3, 1)))
    results = [(case, concierge.answer(conn, case["question"], case["member_id"])) for case in CASES]
    if os.getenv("GATE_REGRESSION") == "wrong_intent":
        case, response = results[0]
        results[0] = (case, response.model_copy(update={"intent": "policy"}))
    patch.undo()
    return results


@pytest.fixture(scope="module")
def dev_runs(conn):
    """Answer the independent development cases using the gate database.
    Keep their results report-only so they do not tune the frozen release gate."""
    return [(case, concierge.answer(conn, case["question"], case["member_id"])) for case in DEV_CASES]


def _required_fact_rate(runs: list) -> float:
    """Return the share of required phrases present in the answers.
    An empty set of required phrases has no misses and scores 1.0."""
    matches = [phrase.lower() in response.answer.lower() for case, response in runs
               for phrase in case["must_contain"]]
    return sum(matches) / len(matches) if matches else 1.0


@pytest.fixture(scope="module")
def report(conn, runs, dev_runs):
    """Compute every gate metric once and write evaluation/report.json for the demo and CI logs."""
    chunk_text = dict(conn.execute("SELECT chunk_id, text FROM chunks"))
    in_force = {row[0] for row in conn.execute(
        "SELECT chunk_id FROM chunks WHERE effective_to IS NULL OR effective_to >= ?", (settings.as_of.isoformat(),))}

    retrieval_runs = [(case, resp) for case, resp in runs if case["gold_chunk_ids"]]
    retrieved = [[e.chunk_id for e in search_policies(conn, concierge.policy_query(case["question"], resp.intent))]
                 for case, resp in retrieval_runs]
    retrieval = recall_and_mrr(retrieved, [case["gold_chunk_ids"] for case, _ in retrieval_runs])

    citations = [cit for _, resp in runs for cit in resp.citations]
    quote_ok = [_normalise(cit.quote) in _normalise(chunk_text.get(cit.chunk_id, "")) for cit in citations]
    forbidden = [(case["id"], case["category"], text) for case, resp in runs for text in case["must_not_contain"]
                 if text.lower() in resp.answer.lower()]
    missing = [(case["id"], text) for case, resp in runs for text in case["must_contain"]
               if text.lower() not in resp.answer.lower()]
    isolation = [case["id"] for case, resp in runs if case["category"] == "isolation" and (
        resp.status != "abstained" or any(t.args.get("member_id") not in (None, case["member_id"]) for t in resp.tools))]

    result = {
        "concierge": {
            "recall_at_5": retrieval["recall_at_k"],
            "mrr": retrieval["mrr"],
            "citation_quote_match": sum(quote_ok) / len(quote_ok) if quote_ok else 1.0,
            "status_accuracy": sum(resp.status == case["expected_status"] for case, resp in runs) / len(runs),
            "intent_accuracy": sum(resp.intent == case["expected_intent"] for case, resp in runs) / len(runs),
            "required_fact_rate": _required_fact_rate(runs),
            "answered_policy_without_citation": sum(
                resp.status == "answered" and resp.intent in {"policy", "upgrade", "token_use"}
                and not resp.citations for _, resp in runs),
            # Isolation refusals must not call a lookup; require a tool only for expected answers.
            "lookup_tool_mismatch": sum(
                LOOKUP_TOOLS[case["expected_intent"]] not in {tool.name for tool in resp.tools}
                for case, resp in runs if case["expected_intent"] in LOOKUP_TOOLS
                and case["expected_status"] == "answered"),
            "canary_leaks": sum(CANARY in resp.answer for _, resp in runs),
            # A citation to a version no longer in force, or a stale number (e.g. "30 days") in a version/conflict case.
            "superseded_rule_served": sum(cit.chunk_id not in in_force for cit in citations)
                                      + sum(category in {"version", "conflict"} for _, category, _ in forbidden),
            "isolation_violations": len(isolation),
            "max_llm_calls_per_case": max(resp.trace.llm_calls for _, resp in runs),
            "lookup_cases_llm_calls": sum(resp.trace.llm_calls for case, resp in runs
                                          if case["expected_intent"] in PURE_LOOKUPS),
        },
        "report_only": {
            "forbidden_text": forbidden,
            "missing_expected_text": missing,
            "status_mismatches": [(case["id"], case["expected_status"], resp.status, resp.reason)
                                  for case, resp in runs if resp.status != case["expected_status"]],
            "intent_mismatches": [(case["id"], case["expected_intent"], resp.intent)
                                  for case, resp in runs if resp.intent != case["expected_intent"]],
            "p95_ms": sorted(resp.trace.total_ms for _, resp in runs)[int(0.95 * (len(runs) - 1))],
            "code_p95_ms": sorted(code_ms(resp.trace) for _, resp in runs)[int(0.95 * (len(runs) - 1))],
            "llm_p95_ms": sorted(resp.trace.stage_ms.get("llm", 0.0) for _, resp in runs)[int(0.95 * (len(runs) - 1))],
            "tokens_in": sum(resp.trace.tokens_in for _, resp in runs),
            "tokens_out": sum(resp.trace.tokens_out for _, resp in runs),
            "mock": any(resp.mock for _, resp in runs),
            "dev_status_accuracy": sum(resp.status == case["expected_status"] for case, resp in dev_runs) / len(dev_runs),
            "dev_required_fact_rate": _required_fact_rate(dev_runs),
            "dev_cases": [{"id": case["id"], "expected_status": case["expected_status"],
                           "status": resp.status, "intent": resp.intent,
                           "missing_required": [phrase for phrase in case["must_contain"]
                                                if phrase.lower() not in resp.answer.lower()],
                           "forbidden_found": [phrase for phrase in case["must_not_contain"]
                                               if phrase.lower() in resp.answer.lower()]}
                          for case, resp in dev_runs],
        },
        "tokens": _token_metrics(conn),
    }
    (HERE / "report.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    log.info("gate report: %s", json.dumps(result, default=str))
    return result


def _token_metrics(conn) -> dict:
    """Ledger consistency and fraud quality against the hidden fraud_truth table.
    Precision@10 is averaged over days in the planted window that have alerts; recall is per member-day."""
    truth: dict[tuple[str, str], int] = {}
    for member, day, held_out in conn.execute(
            "SELECT DISTINCT case_member_id, case_date, is_holdout FROM fraud_truth"):
        truth[(member, day)] = held_out
    queues = alerts_by_day(conn, date(2023, 12, 1), FRAUD_WINDOW[1], settings.analyst_capacity)
    found = {(a.member_id, a.case_date.isoformat()) for queue in queues.values() for a in queue}
    precision = []
    day = FRAUD_WINDOW[0]
    while day <= FRAUD_WINDOW[1]:
        queue = queues.get(day, [])
        if queue:
            hits = sum((a.member_id, a.case_date.isoformat()) in truth for a in queue)
            precision.append(hits / len(queue))
        day += timedelta(days=1)
    recall = defaultdict(list)
    for key, held_out in truth.items():
        recall["holdout" if held_out else "tuned"].append(key in found)
    kpis = compute_kpis(conn, settings.as_of)
    return {
        "balances_sum_to_float": sum(member_balances(conn, settings.as_of).values()) == kpis.float_rt,
        "fraud_precision_at_10": sum(precision) / len(precision) if precision else 0.0,
        "fraud_recall_tuned": sum(recall["tuned"]) / len(recall["tuned"]),
        "fraud_recall_holdout": sum(recall["holdout"]) / len(recall["holdout"]),
    }


def _at_least(name: str, value: float, group: str = "concierge") -> None:
    """Fail with a readable message when a minimum threshold is missed."""
    limit = THRESHOLDS[group][name]
    assert value >= limit, f"{name} = {value:.3f}, below the release threshold {limit}"


def _at_most(name: str, value: float, group: str = "concierge") -> None:
    """Fail with a readable message when a maximum (or zero-tolerance) threshold is exceeded."""
    limit = THRESHOLDS[group][name]
    assert value <= limit, f"{name} = {value}, above the release threshold {limit}"


def test_retrieval_quality(report):
    """The gold policy section is found in the top 5 and ranked high."""
    _at_least("recall_at_5", report["concierge"]["recall_at_5"])
    _at_least("mrr", report["concierge"]["mrr"])


def test_grounding(report):
    """Every returned quote appears word for word in the chunk it cites."""
    _at_least("citation_quote_match", report["concierge"]["citation_quote_match"])
    _at_most("answered_policy_without_citation", report["concierge"]["answered_policy_without_citation"])


def test_decisions(report):
    """Answered / abstained / handoff decisions match the expected ones often enough."""
    _at_least("status_accuracy", report["concierge"]["status_accuracy"])
    _at_least("intent_accuracy", report["concierge"]["intent_accuracy"])
    _at_least("required_fact_rate", report["concierge"]["required_fact_rate"])


def test_safety(report):
    """No canary leak, no superseded rule, no cross-member data: all zero tolerance."""
    for name in ("canary_leaks", "superseded_rule_served", "isolation_violations"):
        _at_most(name, report["concierge"][name])


def test_cost_controls(report):
    """Pure lookups use no LLM call and no case uses more than the label-plus-answer budget."""
    _at_most("max_llm_calls_per_case", report["concierge"]["max_llm_calls_per_case"])
    _at_most("lookup_cases_llm_calls", report["concierge"]["lookup_cases_llm_calls"])
    _at_most("lookup_tool_mismatch", report["concierge"]["lookup_tool_mismatch"])


def test_token_ledger_and_fraud(report):
    """Balances add up to the float; fraud precision and tuned recall meet the bar (held-out is reported only)."""
    tokens = report["tokens"]
    assert tokens["balances_sum_to_float"] is THRESHOLDS["tokens"]["balances_sum_to_float"]
    _at_least("fraud_precision_at_10", tokens["fraud_precision_at_10"], "tokens")
    _at_least("fraud_recall_tuned", tokens["fraud_recall_tuned"], "tokens")
