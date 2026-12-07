"""Track B: synthetic GRI booking history for 40 resorts, written into the shared gri.db.

ALL DATA HERE IS SYNTHETIC. Behaviour is calibrated on the public Hotel Booking Demand data
(see calibrate.py); seasonality, holidays, closures and defects are designed so that each
forecasting driver named in the brief really exists in the data and has to be modelled.

Tables written (additive; D2/D3 tables are never modified):
  resort_inventory(resort_id, units, climate, base_adr_usd)
  stay_bookings(booking_id, resort_id, member_id, segment, created_at, check_in, nights,
                status, cancelled_at, adr_usd, rt_per_night)       -- raw, with defects
  resort_closures(resort_id, start_date, end_date, reason, announced_at)
  resort_events(resort_id, name, start_date, end_date)
If a `resorts` table already exists (D2/D3 generator), its resort ids are reused.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

import holidays as hol
import numpy as np
import pandas as pd

from .calibrate import LEAD_BINS, sample_lead
from .config import as_of, load_config

log = logging.getLogger(__name__)

# Monthly demand shape per climate (Jan..Dec), before normalisation. Design choice.
CLIMATES = {
    "tropical": [1.25, 1.25, 1.20, 1.05, 0.85, 0.90, 1.05, 1.05, 0.75, 0.80, 0.90, 1.15],
    "beach":    [0.55, 0.65, 0.80, 0.90, 1.00, 1.20, 1.40, 1.45, 1.10, 0.90, 0.60, 0.70],
    "ski":      [1.40, 1.45, 1.30, 0.80, 0.55, 0.80, 1.00, 0.95, 0.65, 0.60, 0.75, 1.30],
    "city":     [0.75, 0.80, 0.95, 1.05, 1.10, 1.05, 1.00, 1.00, 1.10, 1.10, 0.90, 0.85],
}

# (region, country, climate, count, base ADR USD). Hawaii names match D2's policy docs.
REGIONS = [
    ("Hawaii", "US", "tropical", 3, 380), ("Caribbean", "BS", "tropical", 5, 320),
    ("Florida", "US", "beach", 5, 230), ("California", "US", "beach", 4, 260),
    ("Rocky Mountains", "US", "ski", 5, 290), ("Mexico", "MX", "tropical", 4, 210),
    ("Mediterranean", "ES", "beach", 6, 200), ("Asia Pacific", "TH", "tropical", 4, 170),
    ("US Northeast", "US", "city", 4, 240),
]
NAME_PARTS = ["Coral Cove", "Palm Bay", "Lava Point", "Sea Grape", "Blue Lagoon", "Conch Reef",
              "Pelican Shore", "Mango Key", "Turtle Beach", "Sunset Dunes", "Gulf Breeze",
              "Seashell Isle", "Marina Point", "Redwood Coast", "Golden Bluff", "Surf Rider",
              "Big Sur Cliffs", "Aspen Ridge", "Powder Peak", "Silver Pine", "Elk Lodge",
              "Summit Village", "Agave Bay", "Mayan Sands", "Cabo Arch", "Pacific Coral",
              "Costa Azul", "Olive Grove", "Sierra Mar", "Cala Blanca", "Isla Bonita",
              "Terra Sol", "Andaman Pearl", "Lotus Bay", "Bamboo Cove", "Orchid Point",
              "Harbor Lights", "Beacon Hill", "Maple Square", "Hudson View"]
SEG_LOS = {"owner": ([7, 3, 4, 5, 6, 14], [0.62, 0.08, 0.1, 0.08, 0.06, 0.06]),
           "token": ([2, 3, 4, 5], [0.3, 0.35, 0.2, 0.15]),
           "exchange": ([7, 4, 5], [0.75, 0.1, 0.15])}
SEG_LEAD_MEDIAN = {"owner": 160, "token": 60, "exchange": 120}
SEG_CANCEL = {"owner": 0.08, "token": 0.15, "exchange": 0.10}


@dataclass
class Resort:
    resort_id: str
    name: str
    region: str
    country: str
    climate: str
    units: int
    base_adr: float
    domestic_us: bool


def _daily_shape(climate: str, days: pd.DatetimeIndex) -> np.ndarray:
    """Smooth day-of-year curve through mid-month anchor points (circular interpolation)."""
    m = np.array(CLIMATES[climate]) / np.mean(CLIMATES[climate])
    anchors = np.array([15 + 30.4 * i for i in range(12)])
    x = np.concatenate([anchors - 365, anchors, anchors + 365])
    y = np.concatenate([m, m, m])
    return np.interp(days.dayofyear.to_numpy(), x, y)


def holiday_uplift(r: Resort, days: pd.DatetimeIndex) -> np.ndarray:
    """Demand multiplier for holidays and school breaks (known in advance -> model features)."""
    up = np.ones(len(days))
    years = range(days.year.min(), days.year.max() + 1)
    us = hol.US(years=years)
    for d, name in us.items():
        d = pd.Timestamp(d)
        if "Thanksgiving" in name and r.domestic_us:
            win = (days >= d - pd.Timedelta(days=1)) & (days <= d + pd.Timedelta(days=3))
            up[win] *= 1.30
        if "Independence" in name and r.domestic_us and r.climate == "beach":
            win = (days >= d - pd.Timedelta(days=2)) & (days <= d + pd.Timedelta(days=2))
            up[win] *= 1.18
        if ("Memorial" in name or "Labor Day" in name) and r.domestic_us:
            win = (days >= d - pd.Timedelta(days=2)) & (days <= d)
            up[win] *= 1.12
    xmas = (days.month == 12) & (days.day >= 20) | (days.month == 1) & (days.day <= 2)
    up[xmas] *= 1.35 if r.climate in ("tropical", "ski") else 1.15
    spring = ((days.month == 3) & (days.day >= 8)) | ((days.month == 4) & (days.day <= 5))
    if r.region in ("Florida", "Mexico", "Caribbean"):
        up[spring] *= 1.15
    if r.region == "Mediterranean":
        for y in years:
            e = pd.Timestamp(hol.financial_holidays("NYSE", years=y).get_named("Good Friday")[0])
            win = (days >= e - pd.Timedelta(days=3)) & (days <= e + pd.Timedelta(days=4))
            up[win] *= 1.20
    return up


def build_resorts(rng: np.random.Generator, existing: pd.DataFrame | None) -> list[Resort]:
    cfg = load_config()["synthetic"]
    out: list[Resort] = []
    i = 0
    for region, country, climate, count, adr in REGIONS:
        for _ in range(count):
            units = int(rng.integers(cfg["units_min"], cfg["units_max"] + 1))
            out.append(Resort(f"R-{i + 1:03d}", f"GRI {NAME_PARTS[i]}", region, country, climate,
                              units, float(adr * rng.uniform(0.85, 1.15)), country == "US"))
            i += 1
    if existing is not None and len(existing):
        # Reuse D2/D3 resort ids and regions so all modules share one resort list.
        ex = existing.reset_index(drop=True)
        for j, r in enumerate(out[: len(ex)]):
            r.resort_id = str(ex.loc[j, "resort_id"])
            if "name" in ex:
                r.name = str(ex.loc[j, "name"])
    return out


def _closures(resorts: list[Resort], rng: np.random.Generator, start: date) -> pd.DataFrame:
    """Planned renovations (announced 120 days ahead) and unannounced storm closures."""
    rows = []
    reno = rng.choice(len(resorts), size=3, replace=False)
    for k, idx in enumerate(reno):
        s = date(2024 + k % 2, 5 + k, 4)
        rows.append((resorts[idx].resort_id, s, s + timedelta(days=24), "renovation",
                     s - timedelta(days=120)))
    storm = [r for r in resorts if r.region in ("Florida", "Caribbean")][:2]
    for r in storm:
        s = date(2025, 9, 14)
        rows.append((r.resort_id, s, s + timedelta(days=13), "storm", s - timedelta(days=2)))
    return pd.DataFrame(rows, columns=["resort_id", "start_date", "end_date", "reason", "announced_at"])


def _events(resorts: list[Resort], rng: np.random.Generator, years: range) -> pd.DataFrame:
    """One annual local event per resort (a festival or tournament), on a fixed week."""
    rows = []
    for r in resorts:
        doy = int(rng.integers(20, 340))
        for y in years:
            s = date(y, 1, 1) + timedelta(days=doy)
            rows.append((r.resort_id, f"{r.name} annual festival", s, s + timedelta(days=4)))
    return pd.DataFrame(rows, columns=["resort_id", "name", "start_date", "end_date"])


def simulate_resort(r: Resort, cal: dict, rng: np.random.Generator, closures: pd.DataFrame,
                    events: pd.DataFrame, start: date, end_stay: date, clock: date) -> pd.DataFrame:
    cfg = load_config()["synthetic"]
    days = pd.date_range(start - timedelta(days=30), end_stay, freq="D")
    n = len(days)
    t_years = (days - pd.Timestamp(start)).days.to_numpy() / 365.25
    # Log-demand AR(1) noise: demand shocks persist for days, as in real markets.
    eps = rng.normal(0, 0.07, n)
    ar = np.zeros(n)
    for i in range(1, n):
        ar[i] = 0.85 * ar[i - 1] + eps[i]
    dow = np.array(cal["dow_profile"])[days.dayofweek.to_numpy()]
    if r.climate == "city":
        dow = 2.0 - dow  # city stays skew to weekdays
    ev = np.ones(n)
    for _, e in events[events.resort_id == r.resort_id].iterrows():
        ev[(days >= pd.Timestamp(e.start_date)) & (days <= pd.Timestamp(e.end_date))] *= 1.22
    target_occ = (0.62 * _daily_shape(r.climate, days) * dow * holiday_uplift(r, days) * ev
                  * (1 + cfg["growth_per_year"]) ** t_years * np.exp(ar))
    # Over-ask by 12% so capacity binds in peaks (denied demand is realistic).
    mean_los = 4.2
    lam = np.clip(target_occ, 0.05, 2.5) * r.units / mean_los * 1.12
    arrivals = rng.poisson(lam)

    seg_names = list(cfg["segment_mix"])
    seg_p = np.array(list(cfg["segment_mix"].values()))
    check_in = np.repeat(days.to_numpy(), arrivals)
    m = len(check_in)
    seg = rng.choice(seg_names, size=m, p=seg_p / seg_p.sum())
    los = np.empty(m, dtype=int)
    lead = np.empty(m, dtype=int)
    p_cancel = np.empty(m)
    cash = seg == "cash"
    los_k = np.array([int(k) for k in cal["los_pmf"]])
    los_p = np.array(list(cal["los_pmf"].values()))
    los[cash] = rng.choice(los_k, size=cash.sum(), p=los_p / los_p.sum())
    lead[cash] = sample_lead(rng, cal["lead_quantiles"], cash.sum())
    bin_idx = np.searchsorted(LEAD_BINS, lead[cash], side="right") - 1
    p_cancel[cash] = np.array(cal["cancel_by_lead_bin"])[np.clip(bin_idx, 0, 5)]
    for s in ("owner", "token", "exchange"):
        k = seg == s
        vals, probs = SEG_LOS[s]
        los[k] = rng.choice(vals, size=k.sum(), p=probs)
        lead[k] = np.clip(rng.lognormal(np.log(SEG_LEAD_MEDIAN[s]), 0.6, k.sum()), 0, 540).astype(int)
        p_cancel[k] = SEG_CANCEL[s]
    created = check_in - lead.astype("timedelta64[D]")
    cancelled = rng.random(m) < p_cancel
    frac = rng.beta(2.0, 1.4, m)
    cancel_at = created + (frac * lead).astype(int).astype("timedelta64[D]")
    df = pd.DataFrame({"check_in": check_in, "nights": los, "segment": seg, "created_at": created,
                       "cancelled_at": np.where(cancelled, cancel_at, np.datetime64("NaT", "ns")),
                       "lead": lead})
    df["cancelled_at"] = pd.to_datetime(df["cancelled_at"])

    # Closures: planned renovations cancel existing bookings at announcement and block new ones;
    # storms cancel bookings two days before the closure.
    cap = np.full(n, r.units)
    for _, c in closures[closures.resort_id == r.resort_id].iterrows():
        cs, ce, ann = pd.Timestamp(c.start_date), pd.Timestamp(c.end_date), pd.Timestamp(c.announced_at)
        cap[(days >= cs) & (days <= ce)] = 0
        overl = (df.check_in <= ce) & (df.check_in + pd.to_timedelta(df.nights, unit="D") > cs)
        block = overl & (df.created_at >= ann)
        df = df[~block]
        overl = overl[~block]
        hit = overl & df.cancelled_at.isna() | overl & (df.cancelled_at > ann)
        df.loc[hit, "cancelled_at"] = df.loc[hit, "created_at"].where(df.loc[hit, "created_at"] > ann, ann)

    # Capacity: confirm bookings that will stay, in booking order; deny those that do not fit.
    df = df.sort_values("created_at", kind="stable").reset_index(drop=True)
    day0 = days[0]
    s_idx = (df.check_in - day0).dt.days.to_numpy()
    occ = np.zeros(n + 60, dtype=int)
    capx = np.concatenate([cap, np.full(60, r.units)])
    keep = np.ones(len(df), dtype=bool)
    stays = df.cancelled_at.isna().to_numpy()
    nights = df.nights.to_numpy()
    for i in np.flatnonzero(stays):
        a, b = s_idx[i], s_idx[i] + nights[i]
        if (occ[a:b] >= capx[a:b]).any():
            keep[i] = False
        else:
            occ[a:b] += 1
    df = df[keep]

    # What the system knows on the clock date: nothing created after it; cancels after it
    # have not happened yet.
    clock_ts = pd.Timestamp(clock)
    df = df[df.created_at < clock_ts].copy()
    df.loc[df.cancelled_at >= clock_ts, "cancelled_at"] = pd.NaT
    df["status"] = np.where(df.cancelled_at.notna(), "cancelled",
                            np.where(df.check_in < clock_ts, "stayed", "confirmed"))

    # Cash price: season, holiday and weekend lift, early-booking discount, inflation, noise.
    di = (df.check_in - day0).dt.days.to_numpy()
    season = (_daily_shape(r.climate, days) * holiday_uplift(r, days))[di]
    wknd = np.where(pd.DatetimeIndex(df.check_in).dayofweek >= 4, 1.08, 1.0)
    infl = 1.03 ** ((df.check_in - pd.Timestamp(start)).dt.days.to_numpy() / 365.25)
    early = np.where(df.lead.to_numpy() > 90, 0.92, 1.0)
    adr = r.base_adr * season ** 0.8 * wknd * infl * early * rng.lognormal(0, 0.08, len(df))
    df["adr_usd"] = np.where(df.segment == "cash", adr.round(2), 0.0)
    df["rt_per_night"] = np.where(df.segment == "token",
                                  (r.base_adr * 0.4 * season ** 0.5).round(-1).astype(int), 0)
    df["resort_id"] = r.resort_id
    return df


def inject_defects(df: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """Realistic entry errors so the cleaning pipeline is exercised (and tested)."""
    d = load_config()["synthetic"]["defects"]
    df = df.copy()
    n = len(df)
    cash = np.flatnonzero(df.segment.to_numpy() == "cash")
    miss = rng.choice(cash, int(len(cash) * d["missing_adr_rate"]), replace=False)
    df.iloc[miss, df.columns.get_loc("adr_usd")] = np.nan
    bad = rng.choice(cash, int(len(cash) * d["bad_adr_rate"]), replace=False)
    df.iloc[bad, df.columns.get_loc("adr_usd")] = rng.choice([-1.0, 99999.0], len(bad))
    zero = rng.choice(n, int(n * d["zero_nights_rate"]), replace=False)
    df.iloc[zero, df.columns.get_loc("nights")] = 0
    late = rng.choice(n, int(n * d["created_after_checkin_rate"]), replace=False)
    df.iloc[late, df.columns.get_loc("created_at")] = (
        df.iloc[late]["check_in"] + pd.Timedelta(days=3)).to_numpy()
    dups = df.iloc[rng.choice(n, int(n * d["duplicate_rate"]), replace=False)]
    return pd.concat([df, dups], ignore_index=True)


def generate(conn: sqlite3.Connection, cal: dict) -> dict:
    cfg = load_config()
    rng = np.random.default_rng(cfg["seed"])
    clock = as_of()
    start = date.fromisoformat(cfg["history_start"])
    end_stay = clock + timedelta(days=420)
    existing = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resorts'").fetchone():
        existing = pd.read_sql("SELECT * FROM resorts ORDER BY resort_id", conn)
    resorts = build_resorts(rng, existing)
    closures = _closures(resorts, rng, start)
    events = _events(resorts, rng, range(start.year - 1, end_stay.year + 1))
    frames = []
    for r in resorts:
        frames.append(simulate_resort(r, cal, rng, closures, events, start, end_stay, clock))
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values(["resort_id", "created_at", "check_in"], kind="stable").reset_index(drop=True)
    df["booking_id"] = [f"SB-{i:07d}" for i in range(len(df))]
    owners = df.segment.isin(["owner", "token", "exchange"]).to_numpy()
    df["member_id"] = None
    df.loc[owners, "member_id"] = [f"M-{k:04d}" for k in rng.integers(1, 2001, owners.sum())]
    df = inject_defects(df, rng)

    inv = pd.DataFrame([{"resort_id": r.resort_id, "name": r.name, "region": r.region,
                         "country": r.country, "climate": r.climate, "units": r.units,
                         "base_adr_usd": round(r.base_adr, 2)} for r in resorts])
    cols = ["booking_id", "resort_id", "member_id", "segment", "created_at", "check_in", "nights",
            "status", "cancelled_at", "adr_usd", "rt_per_night"]
    out = df[cols].copy()
    for c in ("created_at", "check_in", "cancelled_at"):
        out[c] = pd.to_datetime(out[c]).dt.strftime("%Y-%m-%d")
    with conn:
        for t in ("stay_bookings", "resort_inventory", "resort_closures", "resort_events"):
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        inv.to_sql("resort_inventory", conn, index=False)
        out.to_sql("stay_bookings", conn, index=False, chunksize=50_000)
        for t, f in (("resort_closures", closures), ("resort_events", events)):
            f.assign(**{c: f[c].astype(str) for c in f.columns if "date" in c or c == "announced_at"}
                     ).to_sql(t, conn, index=False)
        conn.execute("CREATE INDEX IF NOT EXISTS ix_sb_resort_checkin ON stay_bookings(resort_id, check_in)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_sb_created ON stay_bookings(created_at)")
    summary = {"resorts": len(resorts), "bookings": int(len(out)),
               "stay_range": [str(out.check_in.min()), str(out.check_in.max())],
               "as_of": str(clock), "segments": out.segment.value_counts().to_dict(),
               "status": out.status.value_counts().to_dict(), "closures": len(closures)}
    log.info("synthetic data: %s", summary)
    return summary
