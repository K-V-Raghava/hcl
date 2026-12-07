import numpy as np
import pandas as pd

from app.forecast.data_synthetic import clean
from app.forecast.metrics import bias, mape, wape
from app.forecast.recommend import recommend


def test_wape_and_bias_on_hand_computed_example():
    y = np.array([10.0, 20.0, 30.0])
    f = np.array([12.0, 18.0, 30.0])
    assert wape(y, f) == 4 / 60
    assert bias(y, f) == 0.0
    assert np.isclose(mape(np.array([0.0, 0.5]), np.array([0.2, 0.4])), 0.2)  # zero actual skipped


def test_cleaning_fixes_every_injected_defect():
    raw = pd.DataFrame({
        "booking_id": ["A", "A", "B", "C", "D", "E"],
        "resort_id": "R-001", "member_id": None,
        "segment": ["cash", "cash", "cash", "cash", "owner", "cash"],
        "created_at": ["2025-01-01", "2025-01-01", "2025-01-05", "2025-02-10", "2025-01-01", "2025-01-01"],
        "check_in": ["2025-02-01", "2025-02-01", "2025-02-01", "2025-02-01", "2025-02-01", "2025-02-03"],
        "nights": [2, 2, 0, 3, 7, 2],
        "status": ["stayed"] * 6, "cancelled_at": [None] * 6,
        "adr_usd": [150.0, 150.0, 150.0, -1.0, 99.0, 99999.0],
        "rt_per_night": 0,
    })
    out, rep = clean(raw)
    checks = {c.check: c.count for c in rep.checks}
    assert checks["duplicate_booking_id"] == 1
    assert checks["zero_or_negative_nights"] == 1
    assert checks["created_after_checkin"] == 1
    assert checks["cash_adr_out_of_range"] == 2
    assert checks["non_cash_with_price"] == 1
    assert len(out) == 4
    assert (out.created_at <= out.check_in).all()
    assert out.loc[out.segment == "owner", "adr"].eq(0).all()
    assert out.adr.between(0, 5000).all()


def _fc(occ, otb, ly_otb):
    d = pd.date_range("2026-12-07", periods=7)
    return pd.DataFrame({"property_id": "R-001", "stay_date": d, "h": range(1, 8), "units": 100,
                         "occ_p10": occ - 0.05, "occ_p50": occ, "occ_p90": occ + 0.05,
                         "otb_occ": otb, "ly_otb_occ": ly_otb, "ly_occ": occ,
                         "cash_revenue_usd_p50": 1000.0})


def test_high_demand_with_strong_pace_triggers_rate_increase():
    rec = recommend(_fc(0.95, 0.80, 0.70))
    pricing = rec[rec.category == "pricing"]
    assert len(pricing) == 1 and pricing.iloc[0].priority == "high"
    assert "Raise" in pricing.iloc[0].action


def test_low_demand_with_weak_pace_opens_inventory():
    rec = recommend(_fc(0.40, 0.20, 0.35))
    inv = rec[rec.category == "inventory"]
    assert len(inv) == 1 and inv.iloc[0].priority == "high"


def test_staffing_follows_forecast_rooms():
    rec = recommend(_fc(0.90, 0.60, 0.60))
    staff = rec[rec.category == "staffing"].iloc[0]
    assert "about 6 housekeeping attendants" in staff.action  # 90 rooms / 15 per attendant
