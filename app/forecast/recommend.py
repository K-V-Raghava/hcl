"""Translate resort-day forecasts into weekly pricing, inventory, staffing and risk proposals."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .config import load_config


def weekly_view(fc: pd.DataFrame) -> pd.DataFrame:
    """Aggregate daily forecast and booking pace by resort and Monday-starting week.
    Staffing uses the number of forecast days actually present in a partial week."""
    f = fc.copy()
    f["week_start"] = (f["stay_date"] - pd.to_timedelta(f["stay_date"].dt.dayofweek, unit="D")).dt.normalize()
    f["rooms_p50"] = f["occ_p50"] * f["units"]
    g = f.groupby(["property_id", "week_start"])
    return g.agg(days=("stay_date", "size"), units=("units", "first"),
                 occ_p50=("occ_p50", "mean"), occ_p10=("occ_p10", "mean"), occ_p90=("occ_p90", "mean"),
                 peak_occ=("occ_p50", "max"), rooms_p50=("rooms_p50", "sum"),
                 max_rooms_day=("rooms_p50", "max"), otb_occ=("otb_occ", "mean"),
                 ly_otb_occ=("ly_otb_occ", "mean"), ly_occ=("ly_occ", "mean"),
                 revenue_p50=("cash_revenue_usd_p50", "sum")).reset_index()


def recommend(fc: pd.DataFrame, token_resorts: set[str] | None = None) -> pd.DataFrame:
    """Return weekly proposals based on occupancy, booking pace and uncertainty.
    Mention token channels only for resorts authorized by the D2 catalog."""
    cfg = load_config()["recommendations"]
    w = weekly_view(fc)
    out = []
    for r in w.itertuples():
        channels = "exchange and token channels" if token_resorts and r.property_id in token_resorts else "exchange channels"
        pace = r.otb_occ - r.ly_otb_occ if not math.isnan(r.ly_otb_occ) else float("nan")
        width = r.occ_p90 - r.occ_p10
        ev = (f"forecast {r.occ_p50:.0%} (range {r.occ_p10:.0%}-{r.occ_p90:.0%}), on the books "
              f"{r.otb_occ:.0%}" + (f", pace vs last year {pace:+.0%}" if not math.isnan(pace) else ""))
        base = {"property_id": r.property_id, "week_start": r.week_start.date().isoformat(),
                "occ_p50": round(float(r.occ_p50), 4), "pace_vs_ly": None if math.isnan(pace) else round(float(pace), 4)}
        if r.occ_p50 >= cfg["high_occupancy"] and (math.isnan(pace) or pace >= cfg["pace_up"]):
            out.append({**base, "category": "pricing", "priority": "high", "owner": "Revenue manager",
                        "action": "Raise cash rates and close discounted channels for this week",
                        "evidence": ev})
        elif r.occ_p50 >= cfg["high_occupancy"]:
            out.append({**base, "category": "pricing", "priority": "medium", "owner": "Revenue manager",
                        "action": "Hold rates; stop new promotions, demand is already strong",
                        "evidence": ev})
        elif r.occ_p50 <= cfg["low_occupancy"] and (not math.isnan(pace) and pace <= cfg["pace_down"]):
            out.append({**base, "category": "inventory", "priority": "high", "owner": "Revenue manager",
                        "action": f"Launch a targeted promotion and open rooms to {channels}",
                        "evidence": ev})
        elif r.occ_p50 <= cfg["low_occupancy"]:
            out.append({**base, "category": "inventory", "priority": "medium", "owner": "Inventory team",
                        "action": f"Release surplus rooms to {channels}",
                        "evidence": ev})
        att = int(math.ceil(r.max_rooms_day / cfg["rooms_per_attendant"]))
        avg_att = r.rooms_p50 / r.days / cfg["rooms_per_attendant"]
        out.append({**base, "category": "staffing", "priority": "medium" if r.occ_p50 >= 0.8 else "low",
                    "owner": "Resort general manager",
                    "action": f"Roster about {avg_att:.0f} housekeeping attendants per day (peak day {att})",
                    "evidence": f"{r.rooms_p50:.0f} occupied room-nights forecast this week; "
                                f"{cfg['rooms_per_attendant']} rooms per attendant (assumption)"})
        if width >= cfg["wide_interval"]:
            out.append({**base, "category": "risk", "priority": "medium", "owner": "Revenue manager",
                        "action": "Low confidence: re-check booking pace weekly before committing rates or rosters",
                        "evidence": f"80% range is {width:.0%} wide"})
    rec = pd.DataFrame(out)
    order = {"high": 0, "medium": 1, "low": 2}
    if not rec.empty:
        rec = rec.sort_values(["priority", "week_start", "property_id"],
                              key=lambda s: s.map(order) if s.name == "priority" else s).reset_index(drop=True)
    return rec


def resort_summary(fc: pd.DataFrame, props: pd.DataFrame) -> pd.DataFrame:
    """Summarize occupancy and cash revenue for each resort and horizon band.
    The dashboard uses these rows for its portfolio view and resort selector."""
    rows = []
    for pid, g in fc.groupby("property_id"):
        p = props.set_index("property_id").loc[pid]
        row = {"property_id": pid, "name": p["name"], "region": p.get("region", ""),
               "units": int(p["units"])}
        for a, b in ((1, 30), (31, 60), (61, 90), (1, 90)):
            s = g[(g.h >= a) & (g.h <= b)]
            row[f"occ_{a}_{b}"] = round(float(s.occ_p50.mean()), 4)
            row[f"ly_occ_{a}_{b}"] = round(float(s.ly_occ.mean()), 4) if s.ly_occ.notna().any() else None
        row["cash_revenue_90d_usd"] = round(float(g.cash_revenue_usd_p50.sum()), 0)
        row["room_nights_90d"] = int(np.round((g.occ_p50 * g.units).sum()))
        rows.append(row)
    return pd.DataFrame(rows)
