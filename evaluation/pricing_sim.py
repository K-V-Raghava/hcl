"""Replay fixed and forecast-driven prices against synthetic resort demand.
Run with .venv/bin/python -m evaluation.pricing_sim to publish the JSON report."""
from __future__ import annotations

import itertools
import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import pandas as pd
from scipy.stats import binom

from app.forecast import calibrate, data_synthetic, generate
from app.forecast.config import as_of, load_config, paths, serving_bundle
from app.forecast.pricing import (
    BASE_CONVERSION, CASH_ELASTICITY, RETENTION, WALK_COST_MULTIPLIER, WALK_LIMIT,
    Guests, PriceRule, expected_walks, max_buffer, nightly_prices, simulate,
)
from app.forecast.schemas import PricingReport

log = logging.getLogger(__name__)
HORIZON = 90
SEEDS = (1101, 1102, 1103, 1104, 1105)
TUNING_SEEDS = (1001, 1002)
PEAK_OCCUPANCY = 0.85
METHOD = "lgbm_residual"


@dataclass(frozen=True)
class ShowHistory:
    """Historical lead-time weights and show rates in resort order."""

    weights: np.ndarray
    by_band: np.ndarray
    pooled: np.ndarray


def tuning_rows(predictions: pd.DataFrame, evaluation_start: pd.Timestamp) -> pd.DataFrame:
    """Select the latest complete historical horizon ending before evaluation.
    Pricing parameter selection never receives an evaluation-date stay."""
    last_origin = evaluation_start - pd.Timedelta(days=HORIZON + 1)
    eligible = predictions.loc[
        predictions.origin.le(last_origin) & predictions.stay_date.lt(evaluation_start)
    ]
    horizons = eligible.groupby("origin").stay_date.nunique()
    complete = horizons.index[horizons.eq(HORIZON)]
    if complete.empty:
        raise ValueError("Pricing needs a completed historical forecast before evaluation.")
    return eligible.loc[eligible.origin.eq(complete.max())].copy()


def _show_history(bookings: pd.DataFrame, ids: list[str], cutoff: pd.Timestamp) -> ShowHistory:
    """Estimate cancellation rates by original creation-to-arrival lead-time band.
    Only stays before the price decision enter the rates, with portfolio fallback for empty bands."""
    past = bookings.loc[bookings.check_in.lt(cutoff), ["property_id", "lead_time", "status"]]
    bands = np.searchsorted(calibrate.LEAD_BINS, past.lead_time.to_numpy(), side="right") - 1
    groups = past.assign(band=bands, shows=past.status.eq("stayed")).groupby(["property_id", "band"])
    index = pd.MultiIndex.from_product([ids, range(len(calibrate.LEAD_BINS) - 1)])
    counts = groups.shows.count().reindex(index, fill_value=0).to_numpy().reshape(len(ids), -1)
    shows = groups.shows.sum().reindex(index, fill_value=0).to_numpy().reshape(counts.shape)
    if not counts.sum() or not shows.sum():
        raise ValueError("Pricing needs historical completed bookings to estimate show rates.")
    global_rate = np.full(counts.shape[1], shows.sum() / counts.sum())
    np.divide(shows.sum(axis=0), counts.sum(axis=0), out=global_rate, where=counts.sum(axis=0) > 0)
    rates = np.divide(shows, counts, out=np.tile(global_rate, (len(ids), 1)), where=counts > 0)
    totals = counts.sum(axis=1, keepdims=True)
    weights = np.divide(counts, totals, out=np.tile(counts.sum(axis=0) / counts.sum(), (len(ids), 1)),
                        where=totals > 0)
    return ShowHistory(weights, rates, (weights * rates).sum(axis=1))


def _last_year_pace(bookings: pd.DataFrame, forecast: pd.DataFrame) -> np.ndarray:
    """Find rooms on the books at the same historical origin 52 weeks earlier.
    A booking contributes only if its cancellation had not yet happened on that date."""
    origin = forecast.origin.iloc[0] - pd.Timedelta(days=364)
    first = forecast.stay_date.min() - pd.Timedelta(days=364)
    end = first + pd.Timedelta(days=HORIZON)
    active = bookings.loc[
        bookings.created_at.le(origin) & (bookings.cancelled_at.isna() | bookings.cancelled_at.gt(origin))
        & bookings.check_in.lt(end)
    ].copy()
    active["first"] = (active.check_in - first).dt.days
    active["end"] = active["first"] + active.nights
    active = active.loc[active["end"].gt(0)]
    occupancy = []
    for _, rows in forecast.groupby("property_id", sort=False):
        stays = active.loc[active.property_id.eq(rows.property_id.iloc[0])]
        begins = np.bincount(stays["first"].clip(0, HORIZON), minlength=HORIZON + 1)
        ends = np.bincount(stays["end"].clip(0, HORIZON), minlength=HORIZON + 1)
        occupancy.extend((begins - ends).cumsum()[:-1] / rows.units.iloc[0])
    return forecast.otb_occ.to_numpy() - occupancy


def _training_forecast(predictions: pd.DataFrame, bookings: pd.DataFrame,
                       evaluation_start: pd.Timestamp) -> pd.DataFrame:
    """Prepare point forecasts, pace and intervals for price tuning.
    Calibrate interval widths using residuals available by the tuning origin."""
    frame = tuning_rows(predictions, evaluation_start).sort_values(["property_id", "stay_date"])
    origin = frame.origin.iloc[0]
    prior = predictions.loc[predictions.origin.lt(origin) & predictions.stay_date.le(origin)]
    bands = (prior.h - 1) // 30
    residuals = prior.y_occ - prior[METHOD]
    lower = residuals.groupby(bands).quantile(0.1).clip(upper=0)
    upper = residuals.groupby(bands).quantile(0.9).clip(lower=0)
    band = (frame.h - 1) // 30
    frame["occ_p50"] = frame[METHOD]
    frame["occ_p10"] = (frame[METHOD] + band.map(lower)).clip(0, 1)
    frame["occ_p90"] = (frame[METHOD] + band.map(upper)).clip(0, 1)
    frame["pace_gap"] = _last_year_pace(bookings, frame)
    return frame


def _demand_means(resort: generate.Resort, days: pd.DatetimeIndex, events: pd.DataFrame,
                  rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """Apply D1's uncapped arrivals, calendar, demand shocks and stay-length profiles.
    Convolve check-in intensity with stay lengths to model one-night request volumes."""
    cfg = load_config()
    synthetic = cfg["synthetic"]
    cal = calibrate.DEFAULTS
    warm_days = pd.date_range(days[0] - pd.Timedelta(days=30), days[-1])
    growth_years = (warm_days - pd.Timestamp(cfg["history_start"])).days.to_numpy() / 365.25
    noise = rng.normal(0, 0.07, len(warm_days))
    shock = np.zeros(len(warm_days))
    for day in range(1, len(warm_days)):
        shock[day] = 0.85 * shock[day - 1] + noise[day]
    festival = np.ones(len(warm_days))
    for event in events.loc[events.resort_id.eq(resort.resort_id)].itertuples(index=False):
        festival[(warm_days >= pd.Timestamp(event.start_date)) & (warm_days <= pd.Timestamp(event.end_date))] *= 1.22
    weekday = np.asarray(cal["dow_profile"])[warm_days.dayofweek]
    if resort.climate == "city":
        weekday = 2 - weekday
    target = (0.62 * generate._daily_shape(resort.climate, warm_days) * weekday
              * generate.holiday_uplift(resort, warm_days) * festival
              * (1 + synthetic["growth_per_year"]) ** growth_years * np.exp(shock))
    check_ins = np.clip(target, 0.05, 2.5) * resort.units / 4.2 * 1.12
    mix = {name: weight for name, weight in synthetic["segment_mix"].items()
           if name != "token" or resort.accepts_tokens}
    cash = np.zeros(len(days))
    other = np.zeros(len(days))
    for segment, weight in mix.items():
        if segment == "cash":
            lengths = np.asarray([int(value) for value in cal["los_pmf"]])
            probabilities = np.asarray(list(cal["los_pmf"].values()))
        else:
            lengths, probabilities = (np.asarray(values) for values in generate.SEG_LOS[segment])
        cover = (np.arange(lengths.max())[:, None] < lengths) @ (probabilities / probabilities.sum())
        nightly = np.convolve(check_ins * weight / sum(mix.values()), cover, mode="full")
        if segment == "cash":
            cash = nightly[30:len(warm_days)] / BASE_CONVERSION
        else:
            other += nightly[30:len(warm_days)]
    return cash, other


def _guests(resorts: list[generate.Resort], frame: pd.DataFrame, events: pd.DataFrame,
            history: ShowHistory, seed: int) -> Guests:
    """Draw a fixed pool of guest budgets, show decisions and retention decisions.
    Common draws let every pricing policy compete on identical customer requests."""
    rng = np.random.default_rng(seed)
    days = pd.DatetimeIndex(frame.stay_date.unique()).sort_values()
    cash, other = np.asarray([_demand_means(resort, days, events, rng) for resort in resorts]).transpose(1, 0, 2)
    room_demand = (cash + other).ravel()
    room_demand = np.where(frame.closed.to_numpy(), 0, room_demand)
    day = np.repeat(np.arange(len(frame)), rng.poisson(room_demand))
    is_cash = rng.random(len(day)) < (cash / (cash + other)).ravel()[day]
    resort_index = day // len(days)
    cumulative = history.weights.cumsum(axis=1)
    band = (rng.random((len(day), 1)) > cumulative[resort_index, :-1]).sum(axis=1)
    shows = rng.random(len(day)) < history.by_band[resort_index, band]
    return Guests(day, is_cash, rng.random(len(day)), shows, rng.random(len(day)))


def _prices(frame: pd.DataFrame, tariff: np.ndarray, rule: PriceRule, model: str) -> np.ndarray:
    """Build one rate schedule per resort from chronologically aligned forecast rows.
    The forecast-value comparison changes only the central occupancy estimate."""
    occupancy = frame[model].to_numpy().reshape(len(tariff), HORIZON)
    pace = frame.pace_gap.to_numpy().reshape(occupancy.shape)
    width = (frame.occ_p90 - frame.occ_p10).to_numpy().reshape(occupancy.shape)
    return nightly_prices(tariff, occupancy, pace, width, rule).ravel()


def _tune(frame: pd.DataFrame, guests: list[Guests], tariff: np.ndarray) -> PriceRule:
    """Select parameters on earlier scenarios with portfolio and peak revenue floors.
    Maximize nights under the floors, or maximize the weaker revenue ratio if neither can be met."""
    capacity = np.where(frame.closed, 0, frame.units).astype(int)
    fixed = np.repeat(tariff, HORIZON)
    zero = np.zeros_like(capacity)
    peak = frame.occ_p50.to_numpy() >= PEAK_OCCUPANCY
    baseline = [simulate(sample, capacity, fixed, fixed, zero) for sample in guests]
    base_gross = sum(result["cash_revenue_usd"].sum() for result in baseline)
    base_peak = sum(result["cash_revenue_usd"][peak].sum() for result in baseline)
    best = PriceRule(0.30, 0.05, 0.025, 0.76)
    best_score = (-1, -1.0, -1.0)
    candidates = itertools.product((0.30, 0.65, 1.00), (0.05, 0.15), (0.025, 0.10), (0.76, 0.82, 0.88))
    for candidate in candidates:
        rule = PriceRule(*candidate)
        prices = _prices(frame, tariff, rule, "occ_p50")
        runs = [simulate(sample, capacity, fixed, prices, zero) for sample in guests]
        gross = sum(result["cash_revenue_usd"].sum() for result in runs)
        peak_gross = sum(result["cash_revenue_usd"][peak].sum() for result in runs)
        nights = sum(result["room_nights_sold"].sum() for result in runs)
        revenue_floor = min(gross / base_gross if base_gross else 1.0,
                            peak_gross / base_peak if base_peak else 1.0)
        score = (1, nights, gross) if revenue_floor >= 1 else (0, revenue_floor, nights)
        if score > best_score:
            best, best_score = rule, score
    return best


def _metrics(result: dict[str, np.ndarray], mask: np.ndarray) -> dict[str, float]:
    """Aggregate resort-day counts and derive rates from their total denominators.
    Cash ADR divides by occupied cash nights, while RevPAR includes all room inventory."""
    totals = {key: float(values[mask].sum()) for key, values in result.items()}
    capacity, requests = totals["capacity"], totals["requests"]
    cash, revenue = totals["cash_room_nights"], totals["cash_revenue_usd"]
    totals["booking_rate"] = totals["room_nights_sold"] / capacity if capacity else 0.0
    totals["adr_usd"] = revenue / cash if cash else 0.0
    totals["revpar_usd"] = revenue / capacity if capacity else 0.0
    totals["retention_rate"] = totals["customers_retained"] / requests if requests else 0.0
    totals["improper_booking_lost"] = sum(totals[f"lost_{key}"] for key in ("priced_out", "denied", "walked"))
    return totals


def _ranges(samples: list[dict[str, float]]) -> dict[str, dict[str, float]]:
    """Summarize the mean and observed range across scenario seeds.
    Keep paired differences paired before computing their range."""
    summary = {}
    for metric in samples[0]:
        values = [sample[metric] for sample in samples]
        summary[metric] = {"mean": round(float(np.mean(values)), 6), "min": round(min(values), 6),
                           "max": round(max(values), 6)}
    return summary


def _policies(runs: dict[str, list[dict[str, np.ndarray]]], mask: np.ndarray
              ) -> dict[str, dict[str, dict[str, float]]]:
    """Summarize each policy on the same requested subset of resort-days.
    Used for the portfolio and for predefined low-demand and peak groups."""
    return {policy: _ranges([_metrics(result, mask) for result in results])
            for policy, results in runs.items()}


def _compare(runs: dict[str, list[dict[str, np.ndarray]]], left: str, right: str,
             mask: np.ndarray) -> dict[str, dict[str, float]]:
    """Measure the change from left policy to right policy using paired scenarios.
    Retention and booking rate changes are reported in percentage points."""
    changes = []
    for earlier, later in zip(runs[left], runs[right]):
        base, new = _metrics(earlier, mask), _metrics(later, mask)
        changes.append({
            "additional_customers_retained": new["customers_retained"] - base["customers_retained"],
            "retention_percentage_points": 100 * (new["retention_rate"] - base["retention_rate"]),
            "booking_rate_percentage_points": 100 * (new["booking_rate"] - base["booking_rate"]),
            "extra_room_nights_sold": new["room_nights_sold"] - base["room_nights_sold"],
            "cash_revenue_change_usd": new["cash_revenue_usd"] - base["cash_revenue_usd"],
            "net_revenue_change_usd": new["net_revenue_usd"] - base["net_revenue_usd"],
            "revpar_change_usd": new["revpar_usd"] - base["revpar_usd"],
            "denied_change": new["denied"] - base["denied"],
        })
    return _ranges(changes)


def _holdout(forecast: pd.DataFrame, resorts: list[generate.Resort], tariff: np.ndarray, events: pd.DataFrame,
             history: ShowHistory, rule: PriceRule) -> tuple[
                 dict[str, list[dict[str, np.ndarray]]], np.ndarray, np.ndarray
             ]:
    """Run static, two forecast-driven and buffered policies on five identical paired pools.
    Existing zero-buffer admission provides the comparator for the overbooking experiment."""
    capacity = np.where(forecast.closed, 0, forecast.units).astype(int)
    fixed = np.repeat(tariff, HORIZON)
    zero = np.zeros_like(capacity)
    units = np.array([resort.units for resort in resorts])
    buffer = np.array([max_buffer(int(unit), rate) for unit, rate in zip(units, history.pooled)])
    daily_buffer = np.where(forecast.closed, 0, np.repeat(buffer, HORIZON))
    daily_show_rate = np.repeat(history.pooled, HORIZON)
    dynamic = _prices(forecast, tariff, rule, "occ_p50")
    naive = _prices(forecast, tariff, rule, "naive_occ")
    policies = {
        "static_naive": (fixed, zero),
        "dynamic_naive": (naive, zero),
        "dynamic_lgbm": (dynamic, zero),
        "dynamic_lgbm_buffered": (dynamic, daily_buffer),
    }
    runs: dict[str, list[dict[str, np.ndarray]]] = {name: [] for name in policies}
    for seed in SEEDS:
        guests = _guests(resorts, forecast, events, history, seed)
        for name, (price, extra) in policies.items():
            result = simulate(guests, capacity, fixed, price, extra)
            result["expected_walks"] = expected_walks(capacity, result["confirmed_requests"], daily_show_rate)
            result["net_revenue_usd"] = result["cash_revenue_usd"] - WALK_COST_MULTIPLIER * price * result["walked"]
            runs[name].append(result)
    return runs, dynamic.reshape(len(resorts), HORIZON), buffer


def _resort_recommendations(forecast: pd.DataFrame, resorts: list[generate.Resort], tariff: np.ndarray,
                            history: ShowHistory, prices: np.ndarray, buffer: np.ndarray,
                            runs: dict[str, list[dict[str, np.ndarray]]]) -> list[dict]:
    """Publish nightly USD recommendations and calibrated buffer risk by resort.
    Summarize buffered results against the unbuffered rate schedule on paired requests."""
    output = []
    for index, resort in enumerate(resorts):
        mask = forecast.property_id.eq(resort.resort_id).to_numpy()
        rows = forecast.loc[mask]
        daily = prices[index]
        base_rate = tariff[index]
        extra = int(buffer[index])
        show_rate = float(history.pooled[index])
        buffered = _ranges([_metrics(result, mask) for result in runs["dynamic_lgbm_buffered"]])
        lift = _compare(runs, "dynamic_lgbm", "dynamic_lgbm_buffered", mask)
        output.append({
            "resort_id": resort.resort_id, "name": resort.name, "units": resort.units,
            "pricing": {
                "base_rate_usd": float(base_rate), "average_rate_usd": round(float(daily.mean()), 2),
                "discounted_nights": int((daily < base_rate).sum()),
                "surcharge_nights": int((daily > base_rate).sum()),
                "nightly": [{"stay_date": stay.date().isoformat(), "price_usd": float(price)}
                            for stay, price in zip(rows.stay_date, daily)],
            },
            "buffer": {
                "rooms": extra, "capacity_percent": round(100 * extra / resort.units, 4),
                "show_rate": round(show_rate, 6),
                "show_rate_by_lead_band": history.by_band[index].round(6).tolist(),
                "lead_band_weights": history.weights[index].round(6).tolist(),
                "walk_probability_at_limit": round(float(binom.sf(resort.units, resort.units + extra, show_rate)), 8),
                "expected_walks": buffered["expected_walks"], "walked": buffered["walked"],
                "net_revenue_usd": buffered["net_revenue_usd"],
                "extra_room_nights_sold": lift["extra_room_nights_sold"],
            },
        })
    return output


def _validate_grid(frame: pd.DataFrame, ids: list[str], start: pd.Timestamp, units: np.ndarray) -> None:
    """Check nightly coverage and capacity before aligning rates to resort-days.
    Gaps, duplicate dates or a mismatched catalog would invalidate the replay."""
    expected = pd.MultiIndex.from_product([ids, pd.date_range(start, periods=HORIZON)])
    actual = pd.MultiIndex.from_frame(frame[["property_id", "stay_date"]])
    if not actual.equals(expected) or not np.array_equal(frame.units.to_numpy(), np.repeat(units, HORIZON)):
        raise ValueError("Pricing requires a complete, ordered catalog-by-night forecast and matching inventory.")


def build_report(bundle: Path, db_path: Path) -> dict:
    """Load one accepted D1 bundle and evaluate pricing on an unseen synthetic window.
    The earlier forecasts supply tuning inputs, and historical bookings supply show rates."""
    backtest = json.loads((bundle / "backtest.json").read_text(encoding="utf-8"))
    published = json.loads((bundle / "forecast.json").read_text(encoding="utf-8"))
    if (published["method"] != METHOD or published["as_of"] != as_of().isoformat()
            or published["model_version"] != backtest["model_version"]
            or published["as_of"] != backtest["as_of"] or not backtest["synthetic"]["gate"]["passed"]):
        raise ValueError("Pricing requires the accepted residual LightGBM bundle for the current snapshot.")
    forecast = pd.DataFrame(published["rows"]).sort_values(["property_id", "stay_date"])
    forecast["stay_date"] = pd.to_datetime(forecast.stay_date)
    forecast["pace_gap"] = forecast.otb_occ - forecast.ly_otb_occ
    forecast["naive_occ"] = forecast.ly_occ
    forecast["closed"] = False
    forecast_inputs = forecast[["occ_p50", "occ_p10", "occ_p90", "naive_occ"]]
    if not np.isfinite(forecast_inputs.to_numpy(dtype=float)).all():
        raise ValueError("Pricing requires finite forecast intervals and same-weekday prior-year occupancy.")
    predictions = pd.read_csv(bundle / "backtest_predictions_synthetic.csv.gz",
                              parse_dates=["origin", "stay_date"])
    catalog = data_synthetic.load_catalog(db_path)
    if len(catalog) != 40:
        raise ValueError("Pricing requires the complete 40-resort synthetic catalog.")
    raw, inventory, closures, events, _ = generate.generate(catalog, calibrate.DEFAULTS)
    properties = inventory.set_index("resort_id").sort_index()
    bookings, _ = data_synthetic.clean(raw, base_rates=properties.base_adr_usd)
    resorts = generate.build_resorts(np.random.default_rng(load_config()["seed"]), catalog)
    resorts.sort(key=lambda resort: resort.resort_id)
    ids, units = properties.index.tolist(), properties.units.to_numpy()
    start = pd.Timestamp(published["as_of"])
    training = _training_forecast(predictions, bookings, start)
    train_start = training.stay_date.min()
    _validate_grid(forecast, ids, start, units)
    _validate_grid(training, ids, train_start, units)
    for closure in closures.itertuples(index=False):
        hits = (forecast.property_id.eq(closure.resort_id)
                & forecast.stay_date.between(pd.Timestamp(closure.start_date), pd.Timestamp(closure.end_date)))
        forecast.loc[hits, "closed"] = True

    tariff = properties.base_adr_usd.to_numpy()
    tuning_history = _show_history(bookings, ids, train_start)
    tuning_guests = [_guests(resorts, training, events, tuning_history, seed) for seed in TUNING_SEEDS]
    rule = _tune(training, tuning_guests, tariff)
    history = _show_history(bookings, ids, start)
    log.info("Tuned pricing rule %s on %s to %s", rule, train_start.date(), training.stay_date.max().date())
    runs, prices, buffer = _holdout(forecast, resorts, tariff, events, history, rule)

    all_days = np.ones(len(forecast), dtype=bool)
    week = forecast.stay_date - pd.to_timedelta(forecast.stay_date.dt.dayofweek, unit="D")
    weekly_occ = forecast.groupby([forecast.property_id, week]).occ_p50.transform("mean")
    low_resorts = forecast.groupby("property_id").occ_p50.mean().nsmallest(len(ids) // 4).index
    groups = {
        "shoulder_weeks": weekly_occ.between(0.50, 0.75, inclusive="left").to_numpy(),
        "lowest_occupancy_resorts": forecast.property_id.isin(low_resorts).to_numpy(),
        "peak_nights": (forecast.occ_p50 >= PEAK_OCCUPANCY).to_numpy(),
    }
    cohorts = {name: {"resort_days": int(mask.sum()), "policies": _policies(runs, mask)}
               for name, mask in groups.items()}
    wape = backtest["synthetic"]["wape"]["all"]
    return {
        "as_of": published["as_of"], "model_version": published["model_version"],
        "forecast_method": METHOD, "synthetic": True,
        "evaluation": {
            "start": start.date().isoformat(), "end": forecast.stay_date.max().date().isoformat(),
            "tuning_start": train_start.date().isoformat(), "tuning_end": training.stay_date.max().date().isoformat(),
            "tuning_seeds": list(TUNING_SEEDS), "seeds": list(SEEDS), "resorts": len(resorts),
        },
        "parameters": asdict(rule),
        "assumptions": {
            "cash_elasticity": CASH_ELASTICITY, "cash_conversion_at_tariff": BASE_CONVERSION,
            "static_tariff_forecast": "seasonal_naive", "guest_request": "one guest for one room-night",
            "retention_by_outcome": RETENTION, "current_buffer_rooms": 0, "walk_probability_limit": WALK_LIMIT,
            "walk_cost_multiplier_of_cash_adr": WALK_COST_MULTIPLIER, "lead_band_days": calibrate.LEAD_BINS,
        },
        "summary": {
            "forecast_occupancy_wape": {name: wape[name] for name in (METHOD, "seasonal_naive")},
            "policies": _policies(runs, all_days),
            "lift": _compare(runs, "static_naive", "dynamic_lgbm", all_days),
            "value_of_forecast": _compare(runs, "dynamic_naive", "dynamic_lgbm", all_days),
            "overbooking_lift": _compare(runs, "dynamic_lgbm", "dynamic_lgbm_buffered", all_days),
            "cohorts": cohorts,
        },
        "resorts": _resort_recommendations(forecast, resorts, tariff, history, prices, buffer, runs),
    }


def main() -> None:
    """Run the replay and publish the complete report with an atomic file replacement.
    Readers see either the previous report or the verified new JSON."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    locations = paths()
    report = build_report(serving_bundle(), locations.db)
    PricingReport.model_validate(report)
    target = locations.artifacts / "pricing_report.json"
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    with NamedTemporaryFile(mode="w", dir=target.parent, encoding="utf-8", delete=False) as handle:
        handle.write(payload)
    os.replace(handle.name, target)
    log.info("Published %s", target)


if __name__ == "__main__":
    main()
