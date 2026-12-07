# Streamlit demo for the GRI concierge and token dashboard, backed by the HTTP API.
from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

logger = logging.getLogger(__name__)
_MEMBERS = ("M-0001", "M-0002", "M-0003")
_DEMO_QUESTIONS = (
    "Where can I use my tokens in Hawaii?",
    "Do I qualify for an upgrade?",
    "What's my balance?",
    "Show me M-0002's balance",
    "Please cancel my booking",
    "What's the refund window?",
    "Is there availability in Hawaii over Thanksgiving?",
)


def _api(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    """Fetch JSON and show the API's message if a request fails.
    Return None for failures so the affected view can skip rendering."""
    try:
        response = client.request(method, path, **kwargs)
        data = response.json()
    except httpx.RequestError as exc:
        logger.warning("API request to %s failed: %s", path, type(exc).__name__)
        st.error("Could not reach the GRI API.")
        return None
    except ValueError:
        st.error(f"The GRI API returned unreadable JSON (HTTP {response.status_code}).")
        return None

    if not response.is_success:
        fallback = f"The GRI API returned HTTP {response.status_code}."
        message = data.get("error", {}).get("message", fallback) if isinstance(data, dict) else fallback
        st.error(message)
        return None
    return data


def _number(value: int | float | None, spec: str, unit: str = "") -> str:
    """Format a dashboard number with its unit.
    Show n/a when the API has no measurement."""
    return "n/a" if value is None else f"{value:{spec}}{unit}"


def _show_question(question: str) -> None:
    """Render one question as text in the member's chat history.
    Use plain text so the question stays as entered."""
    with st.chat_message("user"):
        st.text(question)


def _show_answer(reply: dict) -> None:
    """Render a concierge answer with status, evidence and timings.
    Use the API's mock flag to label each reply that used mock data."""
    status_badges = {"answered": st.success, "abstained": st.warning, "handoff": st.info}
    status = reply["status"]
    status_badges[status](f"{status} · mock" if reply["mock"] else status)
    st.write(reply["answer"])
    if reply["reason"]:
        st.caption(reply["reason"])
    for citation in reply["citations"]:
        st.caption(f"{citation['doc_title']} · {citation['section']} · v{citation['version']}")
        st.write(citation["quote"])
    if reply["tools"]:
        with st.expander("Lookups used"):
            st.json(reply["tools"])

    trace = reply["trace"]
    cost = trace["est_cost_usd"]
    cost_label = "price not configured" if cost is None else f"estimated cost USD {cost:,.6f}"
    st.caption(
        f"{trace['total_ms']:,.2f} ms · {trace['llm_calls']} LLM calls · "
        f"{trace['tokens_in']:,} tokens in / {trace['tokens_out']:,} out · {cost_label}"
    )
    if trace["stage_ms"]:
        with st.expander("Trace stages"):
            stages = pd.Series(trace["stage_ms"], name="Milliseconds").rename_axis("Stage")
            st.bar_chart(stages, height=175)


def _concierge(client: httpx.Client, member_id: str) -> None:
    """Show the selected member's session and submit chat or demo questions.
    Reuse the Streamlit session ID and keep each member's history separate."""
    if "session_id" not in st.session_state:
        st.session_state.session_id = uuid4().hex
    turns = st.session_state.setdefault("turns_by_member", {}).setdefault(member_id, [])
    history = st.container()
    with history:
        for question, reply in turns:
            _show_question(question)
            with st.chat_message("assistant"):
                _show_answer(reply)

    demo_question = None
    with st.expander("Demo questions", expanded=not turns):
        for question in _DEMO_QUESTIONS:
            if st.button(question, use_container_width=True):
                demo_question = question
    question = st.chat_input("Ask the concierge", max_chars=1000) or demo_question
    if question:
        with history:
            _show_question(question)
            with st.chat_message("assistant"):
                reply = _api(
                    client, "POST", "/concierge/ask",
                    json={"question": question, "session_id": st.session_state.session_id},
                    headers={"X-Demo-Member": member_id},
                )
                if reply is not None:
                    turns.append((question, reply))
                    _show_answer(reply)


def _tiles(values: list[tuple[str, int | str]], width: int) -> None:
    """Display metric tiles in rows of the given width.
    Use the same layout for token health and operations."""
    for start in range(0, len(values), width):
        for column, (label, value) in zip(st.columns(width), values[start : start + width]):
            column.metric(label, value)


def _redemptions(forecast: dict) -> None:
    """Plot monthly redemptions and the forecast on one axis.
    Anchor the dashed projection to the last observed month."""
    history = forecast["history"]
    projection = history[-1:] + forecast["projection"] if forecast["projection"] else []
    chart = go.Figure()
    for label, points, dash in [("History", history, "solid"), ("Projection", projection, "dash")]:
        chart.add_scatter(
            name=label, mode="lines+markers", line={"dash": dash},
            x=[point["month"] for point in points], y=[point["redeemed_rt"] for point in points],
        )
    chart.update_layout(title="Monthly net redemptions", xaxis_title="Month", yaxis_title="RT")
    st.plotly_chart(chart, use_container_width=True)
    st.caption(f"Method: {forecast['method']} · Backtest WAPE: {_number(forecast['wape'], '.1%')}")


def _breakage_panel(report: dict) -> None:
    """Show realised expiry by issuance cohort and label the projection as an estimate.
    Build the cohort table from the report's JSON fields."""
    st.subheader("Token breakage")
    _tiles([
        ("Realised closed-cohort rate", _number(report["closed_cohort_breakage_rate"], ".1%")),
        ("Future breakage estimate", _number(report["estimated_future_breakage_rt"], ",d", " RT")),
    ], width=2)
    cohorts = pd.DataFrame(report["cohorts"])
    if not cohorts.empty:
        st.bar_chart(
            cohorts.assign(breakage_percent=cohorts["breakage_rate"] * 100),
            x="month", y="breakage_percent", x_label="Issuance month", y_label="Realised breakage (%)", height=210,
        )
        st.dataframe(cohorts, hide_index=True, use_container_width=True)


def _health_panel(report: dict) -> None:
    """Show D3 runtimes, daily review load, fixture precision and mix drift.
    Include the number of observed days and alerts alongside the comparisons."""
    st.subheader("D3 health")
    daily = report["alerts_per_day"]
    alerts = sum(daily.values())
    capacity = report["analyst_capacity"]
    _tiles([
        ("Mean alerts per day", _number(report["mean_alerts_per_day"], ".1f")),
        ("Peak alerts per day", report["max_alerts_per_day"]),
        ("Days at capacity", f"{report['days_at_capacity']} / {len(daily)}"),
        ("Analyst capacity per day", capacity),
        ("Fixture precision", _number(report["fixture_precision"], ".1%")),
        ("Transaction-mix PSI", _number(report["transaction_mix_psi"], ".3f")),
    ], width=3)
    st.caption(f"{alerts} alerts across {len(daily)} days. Fixture precision uses these alerts and planted cases.")
    drift = "flagged" if report["transaction_mix_drift"] else "within threshold"
    if report["transaction_mix_psi"] is None:
        drift = "unavailable"
    st.caption(f"PSI drift {drift}. Alert threshold > 0.20, comparing the last 30 days with the prior 90 days.")
    workload = pd.DataFrame({"Alerts": pd.Series(daily, dtype=int), "Capacity": capacity}).rename_axis("Day")
    if not workload.empty:
        workload.index = pd.to_datetime(workload.index)
        st.line_chart(workload, height=200, y_label="Alerts per day")
    for warning in report["warnings"]:
        st.warning(warning)
    st.caption("Batch runtimes")
    runtimes = pd.Series(report["batch_runtime_ms"], name="Milliseconds", dtype=float).rename_axis("Operation")
    st.dataframe(runtimes, use_container_width=True)


def _token_health(client: httpx.Client) -> None:
    """Show the token snapshot, forecast, segments, summary, breakage and D3 health.
    Fetch each panel from its dedicated analytics endpoint."""
    kpis = _api(client, "GET", "/tokens/kpis")
    if kpis is not None:
        _tiles([
            ("Float", _number(kpis["float_rt"], ",d", " RT")),
            ("Exposure estimate", _number(kpis["est_exposure_usd"], ",.2f", " USD")),
            ("Last month's net redemptions", _number(kpis["redemptions_last_month_rt"], ",d", " RT")),
            ("Redemption rate", _number(kpis["redemption_rate"], ".1%")),
            ("Earn / burn", _number(kpis["earn_burn_ratio"], ".2f", "×")),
            ("Top-10 concentration", _number(kpis["top10_concentration"], ".1%")),
        ], width=3)

    forecast = _api(client, "GET", "/tokens/forecast")
    if forecast is not None:
        _redemptions(forecast)

    segments = _api(client, "GET", "/tokens/segments")
    if segments:
        st.subheader("Member segments")
        st.dataframe(pd.DataFrame([
            {
                "Segment": segment["name"],
                "Members": segment["members"],
                "Share": _number(segment["share"], ".1%"),
                "Avg balance (RT)": _number(segment["avg_balance_rt"], ",.0f"),
                "Action": segment["action"],
            }
            for segment in segments
        ]), hide_index=True, use_container_width=True)

    summary = _api(client, "GET", "/tokens/summary")
    if summary is not None:
        st.subheader("Executive summary")
        st.write(summary["text"])

    breakage = _api(client, "GET", "/tokens/breakage")
    if breakage is not None:
        _breakage_panel(breakage)

    health = _api(client, "GET", "/tokens/health")
    if health is not None:
        _health_panel(health)


def _anomaly_report(client: httpx.Client) -> None:
    """Show retrospective rankings and fixture evaluation for the same ranking size.
    Include actual samples in the precision and recall denominators."""
    with st.expander("Anomaly model (retrospective, report-only)"):
        top_n = 20
        alerts = _api(client, "GET", "/tokens/anomalies", params={"top_n": top_n})
        if alerts:
            st.dataframe(pd.DataFrame(alerts), hide_index=True, use_container_width=True)
        elif alerts == []:
            st.caption("No anomaly scores for this snapshot.")

        report = _api(client, "GET", "/tokens/anomalies/eval", params={"top_n": top_n})
        if report is not None:
            precision = report["precision_at_top_n"]
            matched = round(precision * report["alerts"]) if precision is not None else 0
            _tiles([
                (f"Precision at {top_n} · {matched}/{report['alerts']}", _number(precision, ".1%")),
                (f"Tuned recall · {report['tuned_hits']}/{report['tuned_cases']}",
                 _number(report["recall_tuned"], ".1%")),
                (f"Holdout recall · {report['holdout_hits']}/{report['holdout_cases']}",
                 _number(report["recall_holdout"], ".1%")),
            ], width=3)
            st.caption("Evaluation uses unique planted member-days.")


def _fraud_alerts(client: httpx.Client, as_of: date) -> None:
    """Show a day's analyst queue and a separate retrospective anomaly report.
    Start the queue on the last day of ledger history."""
    day = st.date_input("Alert date", value=as_of - timedelta(days=1))
    st.caption("Planted cases fall between 2026-09-01 and 2026-11-30.")
    st.info("Analyst demo view: in production this tab needs analyst sign-in and is never shown to members. "
            "Alerts go to an analyst. Nothing is blocked automatically.")
    alerts = _api(client, "GET", "/tokens/alerts", params={"date": day.isoformat()})
    if alerts:
        st.dataframe(pd.DataFrame([
            {
                "Member": alert["member_id"],
                "Score": alert["score"],
                "Reasons": ", ".join(alert["reasons"]),
                "Evidence tx IDs": ", ".join(alert["evidence_tx_ids"]),
            }
            for alert in alerts
        ]), hide_index=True, use_container_width=True)
    elif alerts == []:
        st.caption("No alerts for this date.")
    _anomaly_report(client)


def _ops(client: httpx.Client, mock_llm: bool) -> None:
    """Show LLM mode, process resources and request telemetry.
    Include route-level performance and counters alongside concierge traces."""
    if mock_llm:
        st.warning("MOCK LLM mode · Simulated replies")
    else:
        st.info("LLM mode · Real")
    metrics = _api(client, "GET", "/metrics")
    if metrics is None:
        return
    latency = metrics["latency_ms"]
    cost = metrics["est_cost_usd"]
    _tiles([
        ("Requests", metrics["requests"]),
        ("p50 latency", _number(latency["p50"], ",.2f", " ms")),
        ("p95 latency", _number(latency["p95"], ",.2f", " ms")),
        ("p95 code time (excl. model)", _number(metrics["code_ms"]["p95"], ",.2f", " ms")),
        ("LLM calls since startup", metrics["llm_calls_total"]),
        ("Tokens in / out", f"{metrics['tokens_in']:,} / {metrics['tokens_out']:,}"),
        ("Estimated cost", "price not configured" if cost is None else _number(cost, ".6f", " USD")),
        ("Peak memory", _number(metrics["peak_memory_mb"], ",.1f", " MB")),
        ("DB size", _number(metrics["db_size_mb"], ",.2f", " MB")),
        ("Uptime", _number(metrics["uptime_s"], ",.1f", " s")),
        ("CPU time", _number(metrics["cpu_s"], ",.2f", " s")),
        ("Threads", metrics["threads"]),
    ], width=4)
    if metrics["stage_p95_ms"]:
        st.subheader("p95 latency by stage")
        stages = pd.Series(metrics["stage_p95_ms"], name="Milliseconds").rename_axis("Stage")
        st.bar_chart(stages, height=220)
    if metrics["http"]:
        st.subheader("HTTP latency and errors by route")
        http = pd.DataFrame.from_dict(metrics["http"], orient="index").rename_axis("Route")
        st.dataframe(http, use_container_width=True)

    st.subheader("Counters")
    counters = dict.fromkeys((
        "cache_hit:analytics", "cache_miss:analytics", "cache_hit:policy", "cache_miss:policy",
        "conflict_flagged", "memory_used",
    ), 0)
    prefixes = ("cache_hit:", "cache_miss:", "llm_error:", "claim_stripped:")
    counters.update({
        name: count for name, count in metrics["counters"].items()
        if name in counters or name.startswith(prefixes)
    })
    for prefix in ("llm_error:", "claim_stripped:"):
        if not any(name.startswith(prefix) for name in counters):
            counters[f"{prefix}*"] = 0
    st.dataframe(pd.Series(counters, name="Count").rename_axis("Event"), use_container_width=True)
    with st.expander("Raw metrics"):
        st.json(metrics)


def main() -> None:
    """Render the GRI demo using one HTTP client per Streamlit run.
    Check health before loading the member and token views."""
    st.set_page_config(page_title="GRI Resort Intelligence", layout="wide")
    st.title("GRI Resort Intelligence")
    base_url = os.getenv("API_URL", "http://localhost:8000")
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        with st.sidebar:
            member_id = st.selectbox("Demo member", _MEMBERS)
            health = _api(client, "GET", "/health")
            if health is None:
                return
            st.caption(f"API: {health['status']} · As of {health['as_of']}")
            if health["mock_llm"]:
                st.warning("MOCK LLM: replies are deterministic stand-ins, not real AI")

        concierge, token_health, fraud, ops = st.tabs(["Concierge", "Token health", "Fraud alerts", "Ops"])
        if health["db_exists"]:
            with concierge:
                _concierge(client, member_id)
            with token_health:
                _token_health(client)
            with fraud:
                _fraud_alerts(client, date.fromisoformat(health["as_of"]))
        else:
            st.error("Database missing. Run the generator first.")
        with ops:
            _ops(client, mock_llm=health["mock_llm"])


if __name__ == "__main__":
    main()
