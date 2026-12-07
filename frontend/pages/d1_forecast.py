"""Display synthetic occupancy, cash revenue and suggested actions from the D1 HTTP routes."""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

log = logging.getLogger(__name__)


def _get(client: httpx.Client, path: str, params: dict[str, str] | None = None) -> Any:
    """Fetch a D1 response using the shared API URL and the client's timeout.
    Return an empty result after displaying connection, status or JSON errors."""
    try:
        response = client.get(path, params=params)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        log.warning("Forecast request %s returned %s", path, exc.response.status_code)
        st.error(f"Forecast unavailable (HTTP {exc.response.status_code}).")
    except httpx.RequestError as exc:
        log.warning("Forecast request %s failed: %s", path, type(exc).__name__)
        st.error("Could not reach the GRI API.")
    except ValueError:
        st.error("The GRI API returned unreadable forecast data.")
    return None


def render_forecast(client: httpx.Client) -> None:
    """Render a single resort's forecast alongside the portfolio and held-out scores.
    The shared dashboard can call this function with its existing HTTP client."""
    st.header("Occupancy and cash revenue forecast")
    health = _get(client, "/forecast/health")
    if health is None:
        return
    st.caption(f"Synthetic bookings · {health['as_of']} · {health['mode']} run · {health['method']}")
    resorts = _get(client, "/forecast/resorts")
    if not resorts:
        return
    names = {resort["resort_id"]: resort["name"] for resort in resorts}
    resort_id = st.selectbox("Resort", names, format_func=lambda key: f"{key} · {names[key]}")
    outlook, actions, backtest = st.tabs(["Resort outlook", "Actions", "Backtest"])
    with outlook:
        result = _get(client, f"/forecast/occupancy/{resort_id}")
        if result:
            points = pd.DataFrame(result["points"])
            fig = go.Figure([
                go.Scatter(x=points.stay_date, y=points.occ_p90, line=dict(width=0), showlegend=False),
                go.Scatter(x=points.stay_date, y=points.occ_p10, fill="tonexty", line=dict(width=0),
                           name="80% occupancy range"),
                go.Scatter(x=points.stay_date, y=points.occ_p50, name="Forecast"),
                go.Scatter(x=points.stay_date, y=points.otb_occ, name="Already booked", line=dict(dash="dot")),
                go.Scatter(x=points.stay_date, y=points.ly_occ, name="Last year", line=dict(dash="dash")),
            ])
            fig.update_yaxes(tickformat=".0%", title="Occupancy")
            st.plotly_chart(fig, use_container_width=True)
            st.metric("Forecast cash room revenue over 90 days", f"${points.cash_revenue_usd_p50.sum():,.0f}")
        st.dataframe(pd.DataFrame(resorts), hide_index=True)
    with actions:
        rows = _get(client, "/forecast/recommendations", params={"resort_id": resort_id})
        if rows is not None:
            st.dataframe(pd.DataFrame(rows), hide_index=True)
    with backtest:
        scores = _get(client, "/forecast/backtest")
        if scores:
            metrics = pd.DataFrame(scores)
            st.caption("Held-out occupancy WAPE by forecast horizon")
            st.dataframe(metrics.pivot(index=["track", "model"], columns="band", values="wape").style.format("{:.1%}"))


if __name__ == "__main__":
    with httpx.Client(base_url=os.getenv("API_URL", "http://localhost:8000"), timeout=10.0) as client:
        render_forecast(client)
