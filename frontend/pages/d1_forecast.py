"""Streamlit page for D1 (reads the same artifacts as the API). `streamlit run frontend/pages/d1_forecast.py`"""
import json

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from app.forecast.config import paths

A = paths().artifacts
st.title("Occupancy & revenue forecast · next 90 days")
st.caption("SYNTHETIC GRI data. Accuracy on real hotels is in the Backtest tab.")
fc = pd.DataFrame(json.loads((A / "forecast.json").read_text())["rows"])
summ = pd.DataFrame(json.loads((A / "summary.json").read_text())["rows"])
rec = pd.DataFrame(json.loads((A / "recommendations.json").read_text())["rows"])
bt = json.loads((A / "backtest.json").read_text())
t1, t2, t3 = st.tabs(["Resort outlook", "Actions", "Backtest"])
with t1:
    rid = st.selectbox("Resort", summ.property_id, format_func=lambda r: f"{r} · {summ.set_index('property_id').name[r]}")
    f = fc[fc.property_id == rid]
    fig = go.Figure([
        go.Scatter(x=f.stay_date, y=f.occ_p90, line=dict(width=0), showlegend=False),
        go.Scatter(x=f.stay_date, y=f.occ_p10, fill="tonexty", line=dict(width=0), name="80% range"),
        go.Scatter(x=f.stay_date, y=f.occ_p50, name="Forecast"),
        go.Scatter(x=f.stay_date, y=f.otb_occ, name="Already booked", line=dict(dash="dot")),
        go.Scatter(x=f.stay_date, y=f.ly_occ, name="Last year", line=dict(dash="dash"))])
    fig.update_yaxes(tickformat=".0%", title="Occupancy")
    st.plotly_chart(fig, use_container_width=True)
    st.dataframe(summ, hide_index=True)
with t2:
    st.dataframe(rec[rec.property_id == rid] if "rid" in dir() else rec, hide_index=True)
with t3:
    for track in ("public", "synthetic"):
        st.subheader(f"{track} · champion: {bt[track]['method']}")
        st.dataframe(pd.DataFrame(bt[track]["wape"]).round(3))
