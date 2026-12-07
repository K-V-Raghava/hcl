"""Build deterministic synthetic booking fixtures for offline D1 tests."""
import numpy as np
import pandas as pd
import pytest


@pytest.fixture
def toy_bookings() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Create two years of synthetic booking history for one 30-room property.
    A fixed seed gives feature and leakage tests repeatable arrivals and cancellations."""
    rng = np.random.default_rng(7)
    days = pd.date_range("2022-01-01", "2023-12-31")
    rows = []
    for d in days:
        for _ in range(rng.poisson(6)):
            lead = int(rng.integers(0, 120))
            nights = int(rng.integers(1, 6))
            created = d - pd.Timedelta(days=lead)
            canc = created + pd.Timedelta(days=int(rng.integers(0, lead + 1))) if rng.random() < 0.25 else pd.NaT
            rows.append((d, nights, created, canc))
    b = pd.DataFrame(rows, columns=["check_in", "nights", "created_at", "cancelled_at"])
    b["property_id"] = "P1"
    b["booking_id"] = [f"B{i}" for i in range(len(b))]
    b["status"] = np.where(b.cancelled_at.notna(), "cancelled", "stayed")
    b["segment"] = "cash"
    b["adr"] = 100.0
    b["lead_time"] = (b.check_in - b.created_at).dt.days
    props = pd.DataFrame([{"property_id": "P1", "name": "Toy", "region": "Test", "country": "US",
                           "units": 30, "climate": "beach"}])
    return b, props
