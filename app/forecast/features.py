"""Build booking and calendar features as observed at the end of each forecast origin.
Keep realized stay outcomes in separate training and scoring columns."""
from __future__ import annotations

from dataclasses import dataclass

import holidays as hol
import numpy as np
import pandas as pd

LY = 364  # same weekday last year


@dataclass
class PropertyGrid:
    property_id: str
    days: pd.DatetimeIndex         # common calendar (origins and stay dates)
    closure_announced: np.ndarray  # earliest announcement index per stay date, or len(days)
    base_units: int
    otb: np.ndarray                # [origin, stay] rooms on the books
    otb_rev: np.ndarray            # [origin, stay] cash revenue on the books (USD)
    final: np.ndarray              # [stay] occupied rooms (as recorded at the stay date)
    final_rev: np.ndarray          # [stay] cash room revenue
    last_known: int                # index of the last day with complete data


def _interval_grid(n: int, o0: np.ndarray, o1: np.ndarray, s0: np.ndarray, s1: np.ndarray,
                   w: np.ndarray) -> np.ndarray:
    """Sum the booking rectangles over origin and stay dates.
    A two-dimensional difference array counts each stay without expanding its nights."""
    g = np.zeros((n + 1, n + 1), dtype=np.float64)
    o0, o1 = np.clip(o0, 0, n), np.clip(o1, 0, n)
    s0, s1 = np.clip(s0, 0, n), np.clip(s1, 0, n)
    ok = (o0 < o1) & (s0 < s1)
    o0, o1, s0, s1, w = o0[ok], o1[ok], s0[ok], s1[ok], w[ok]
    np.add.at(g, (o0, s0), w)
    np.add.at(g, (o0, s1), -w)
    np.add.at(g, (o1, s0), -w)
    np.add.at(g, (o1, s1), w)
    return g.cumsum(0).cumsum(1)[:n, :n]


def build_grid(bookings: pd.DataFrame, property_id: str, units: int, days: pd.DatetimeIndex,
               last_known: pd.Timestamp, closures: pd.DataFrame | None = None) -> PropertyGrid:
    """Index booked rooms, cash and closure notices by day.
    A future closure becomes visible only after its announcement."""
    b = bookings[bookings.property_id == property_id]
    n = len(days)
    d0 = days[0]
    created = (b.created_at - d0).dt.days.to_numpy()
    cancel = (b.cancelled_at - d0).dt.days.to_numpy(dtype=float, na_value=np.inf)
    cancel = np.where(np.isfinite(cancel), cancel, n).astype(int)
    s0 = (b.check_in - d0).dt.days.to_numpy()
    s1 = s0 + b.nights.to_numpy()
    otb = _interval_grid(n, created, cancel, s0, s1, np.ones(len(b)))
    otb_rev = _interval_grid(n, created, cancel, s0, s1, b.adr.to_numpy())
    final = np.diagonal(otb).copy()
    final_rev = np.diagonal(otb_rev).copy()
    closure_announced = np.full(n, n, dtype=int)
    if closures is not None and len(closures):
        for _, c in closures[closures.resort_id == property_id].iterrows():
            m = (days >= pd.Timestamp(c.start_date)) & (days <= pd.Timestamp(c.end_date))
            announced = (pd.Timestamp(c.announced_at) - d0).days
            closure_announced[m] = np.minimum(closure_announced[m], announced)
    lk = int((last_known - d0).days)
    return PropertyGrid(property_id, days, closure_announced, units, otb.astype(np.float32),
                        otb_rev.astype(np.float32), final, final_rev, lk)


def _trailing_pickup(g: PropertyGrid, horizons: np.ndarray, window: int, by_dow: bool) -> np.ndarray:
    """Average final rooms minus rooms booked in the trailing window of completed stays.
    Return a lookup by origin and horizon, optionally split by weekday."""
    n = len(g.days)
    H = len(horizons)
    P = np.full((H, n), np.nan)
    for i, h in enumerate(horizons):
        d = np.arange(h, n)
        P[i, d] = g.final[d] - g.otb[d - h, d]
    P[:, g.last_known + 1:] = np.nan
    dows = g.days.dayofweek.to_numpy()
    groups = range(7) if by_dow else [None]
    out = np.full((n, H, 7 if by_dow else 1), np.nan)
    for k, grp in enumerate(groups):
        mask = np.isfinite(P) & ((dows == grp)[None, :] if by_dow else True)
        vals = np.where(mask, P, 0.0)
        cs = np.concatenate([np.zeros((H, 1)), vals.cumsum(1)], axis=1)
        cn = np.concatenate([np.zeros((H, 1)), mask.cumsum(1)], axis=1)
        o = np.arange(n)
        hi = o + 1
        lo = np.clip(o + 1 - window, 0, None)
        s = cs[:, hi] - cs[:, lo]
        c = cn[:, hi] - cn[:, lo]
        with np.errstate(invalid="ignore", divide="ignore"):
            out[:, :, k] = (s / c).T
    return out


def calendar_frame(days: pd.DatetimeIndex, country: str, events: pd.DataFrame | None,
                   property_id: str) -> pd.DataFrame:
    """Build known holidays, weekly seasonality and scheduled events.
    The same calendar supplies both tree features and the SARIMAX benchmark."""
    years = range(days.year.min(), days.year.max() + 1)
    try:
        hcal = hol.country_holidays(country, years=years)
    except NotImplementedError:
        hcal = hol.US(years=years)
    us = hol.US(years=years)
    tg = [pd.Timestamp(d) for d, nme in us.items() if "Thanksgiving" in nme]
    tg_arr = np.array(sorted(tg), dtype="datetime64[ns]")
    dv = days.to_numpy()
    idx = np.searchsorted(tg_arr, dv)
    nxt = tg_arr[np.clip(idx, 0, len(tg_arr) - 1)]
    prv = tg_arr[np.clip(idx - 1, 0, len(tg_arr) - 1)]
    dist = np.where(np.abs((dv - nxt) / np.timedelta64(1, "D")) < np.abs((dv - prv) / np.timedelta64(1, "D")),
                    (dv - nxt) / np.timedelta64(1, "D"), (dv - prv) / np.timedelta64(1, "D"))
    f = pd.DataFrame(index=days)
    f["dow"] = days.dayofweek
    f["month"] = days.month
    doy = days.dayofyear.to_numpy()
    for k in (1, 2, 3):
        f[f"doy_sin{k}"] = np.sin(2 * np.pi * k * doy / 365.25)
        f[f"doy_cos{k}"] = np.cos(2 * np.pi * k * doy / 365.25)
    f["is_holiday"] = [d in hcal for d in days.date]
    f["is_us_holiday"] = [d in us for d in days.date]
    f["days_to_thanksgiving"] = np.clip(dist, -15, 15)
    f["xmas_window"] = ((days.month == 12) & (days.day >= 20)) | ((days.month == 1) & (days.day <= 2))
    f["event"] = False
    if events is not None and len(events):
        for _, e in events[events.resort_id == property_id].iterrows():
            f.loc[(days >= pd.Timestamp(e.start_date)) & (days <= pd.Timestamp(e.end_date)), "event"] = True
    return f.astype({c: int for c in ("is_holiday", "is_us_holiday", "xmas_window", "event")})


FEATURES_NO_OTB = ["h", "dow", "month", "doy_sin1", "doy_cos1", "doy_sin2", "doy_cos2",
                   "doy_sin3", "doy_cos3", "is_holiday", "is_us_holiday", "days_to_thanksgiving",
                   "xmas_window", "event", "closed", "units", "ly_final_occ", "ly_final_rev",
                   "recent_occ_28", "recent_occ_ly_28", "trend_ratio", "property_code"]
FEATURES_OTB = ["otb_occ", "otb_rev_pu", "ly_otb_occ", "pace", "ly_pickup", "pickup_trail_28",
                "pickup_fc_occ"]
FEATURES_FULL = FEATURES_NO_OTB + FEATURES_OTB


def feature_rows(g: PropertyGrid, cal: pd.DataFrame, origins: np.ndarray, horizon: int,
                 property_code: int, pickup_dow: np.ndarray, pickup_28: np.ndarray) -> pd.DataFrame:
    """Build one feature row per origin and forecast horizon.
    Indices into the grid separate observable history from future training labels."""
    hs = np.arange(1, horizon + 1)
    O = np.repeat(origins, horizon)
    H = np.tile(hs, len(origins))
    D = O + H
    n = len(g.days)
    ok = D < n
    O, H, D = O[ok], H[ok], D[ok]
    u = float(g.base_units)
    DL, OL = D - LY, O - LY
    valid_ly = (DL >= 0) & (OL >= 0)
    DLc, OLc = np.clip(DL, 0, None), np.clip(OL, 0, None)
    finalp = np.where(np.arange(n) <= g.last_known, g.final, np.nan)
    final_revp = np.where(np.arange(n) <= g.last_known, g.final_rev, np.nan)
    cs = np.concatenate([[0], np.nancumsum(np.nan_to_num(finalp))])

    def win_mean(end_idx: np.ndarray, w: int = 28) -> np.ndarray:
        """Read trailing occupancy ending at each supplied day.
        Prefix sums avoid recomputing the same 28-day windows."""
        lo = np.clip(end_idx - w + 1, 0, None)
        return (cs[end_idx + 1] - cs[lo]) / (end_idx + 1 - lo) / u

    otb_occ = g.otb[O, D] / u
    ly_final = np.where(valid_ly, finalp[DLc] / u, np.nan)
    ly_otb = np.where(valid_ly, g.otb[OLc, DLc] / u, np.nan)
    recent = win_mean(O)
    recent_ly = np.where(OL >= 27, win_mean(np.clip(OL, 0, None)), np.nan)
    dow_d = g.days.dayofweek.to_numpy()[D]
    pk_dow = pickup_dow[O, H - 1, dow_d]
    pk28 = pickup_28[O, H - 1, 0]
    c = cal.iloc[D]
    df = pd.DataFrame({
        "property_id": g.property_id, "origin": g.days[O], "stay_date": g.days[D], "h": H,
        **{col: c[col].to_numpy() for col in cal.columns},
        "closed": (g.closure_announced[D] <= O).astype(int), "units": u,
        "otb_occ": otb_occ, "otb_rev_pu": g.otb_rev[O, D] / u,
        "ly_final_occ": ly_final, "ly_final_rev": np.where(valid_ly, final_revp[DLc] / u, np.nan),
        "ly_otb_occ": ly_otb, "pace": otb_occ - ly_otb, "ly_pickup": ly_final - ly_otb,
        "recent_occ_28": recent, "recent_occ_ly_28": recent_ly,
        "trend_ratio": np.clip(recent / np.where(recent_ly > 0, recent_ly, np.nan), 0.5, 2.0),
        "pickup_trail_28": pk28 / u,
        "pickup_fc_occ": np.clip(otb_occ + np.nan_to_num(pk_dow) / u, 0, None),
        "property_code": property_code,
        "y_occ": np.where(D <= g.last_known, finalp[D] / u, np.nan),
        "y_rev": np.where(D <= g.last_known, final_revp[D] / u, np.nan),
    })
    return df


def build_features(bookings: pd.DataFrame, properties: pd.DataFrame, start: pd.Timestamp,
                   end: pd.Timestamp, last_known: pd.Timestamp, horizon: int, origin_step: int,
                   first_origin: pd.Timestamp, closures: pd.DataFrame | None = None,
                   events: pd.DataFrame | None = None, extra_origins: list[pd.Timestamp] | None = None
                   ) -> tuple[pd.DataFrame, dict[str, PropertyGrid], dict[str, pd.DataFrame]]:
    """Build the aligned model inputs for every requested property and origin.
    Include exact evaluation dates alongside regularly spaced training dates."""
    days = pd.date_range(start, end, freq="D")
    grids: dict[str, PropertyGrid] = {}
    cals: dict[str, pd.DataFrame] = {}
    frames = []
    hs = np.arange(1, horizon + 1)
    for code, p in enumerate(properties.itertuples()):
        g = build_grid(bookings, p.property_id, int(p.units), days, last_known, closures)
        grids[p.property_id] = g
        cal = calendar_frame(days, getattr(p, "country", "US"), events, p.property_id)
        cals[p.property_id] = cal
        pk_dow = _trailing_pickup(g, hs, 364, by_dow=True)
        pk_28 = _trailing_pickup(g, hs, 28, by_dow=False)
        o_first = int((first_origin - days[0]).days)
        origins = list(range(o_first, g.last_known + 1, origin_step))
        for eo in extra_origins or []:
            origins.append(int((eo - days[0]).days))
        origins = np.array(sorted(set(origins)))
        frames.append(feature_rows(g, cal, origins, horizon, code, pk_dow, pk_28))
    feats = pd.concat(frames, ignore_index=True)
    return feats, grids, cals
