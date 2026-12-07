# Streamlit demo for the GRI concierge and token dashboard, backed by the HTTP API.
from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from typing import Any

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
    Keep separate histories when the sidebar identity changes."""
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
                    json={"question": question}, headers={"X-Demo-Member": member_id},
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


def _token_health(client: httpx.Client) -> None:
    """Show the token snapshot, projection, segments and summary.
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


def _fraud_alerts(client: httpx.Client, as_of: date) -> None:
    """Show a day's analyst queue with a reason and evidence for each alert.
    Start on the last day of ledger history."""
    day = st.date_input("Alert date", value=as_of - timedelta(days=1))
    st.caption("Planted cases fall between 2026-09-01 and 2026-11-30.")
    st.info("Alerts go to an analyst. Nothing is blocked automatically.")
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


def _ops(client: httpx.Client) -> None:
    """Show recent concierge telemetry and current process resources.
    Include the unformatted metrics response for inspection."""
    metrics = _api(client, "GET", "/metrics")
    if metrics is None:
        return
    latency = metrics["latency_ms"]
    cost = metrics["est_cost_usd"]
    _tiles([
        ("Requests", metrics["requests"]),
        ("p50 latency", _number(latency["p50"], ",.2f", " ms")),
        ("p95 latency", _number(latency["p95"], ",.2f", " ms")),
        ("LLM calls since startup", metrics["llm_calls_total"]),
        ("Tokens in / out", f"{metrics['tokens_in']:,} / {metrics['tokens_out']:,}"),
        ("Estimated cost", "price not configured" if cost is None else _number(cost, ".6f", " USD")),
        ("Peak memory", _number(metrics["peak_memory_mb"], ",.1f", " MB")),
        ("DB size", _number(metrics["db_size_mb"], ",.2f", " MB")),
    ], width=4)
    if metrics["stage_p95_ms"]:
        st.subheader("p95 latency by stage")
        stages = pd.Series(metrics["stage_p95_ms"], name="Milliseconds").rename_axis("Stage")
        st.bar_chart(stages, height=220)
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
            _ops(client)


if __name__ == "__main__":
    main()
