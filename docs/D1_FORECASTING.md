# D1 · Occupancy & Revenue Forecasting

**Status (2026-12-07):** implemented and backtested. Results come from rolling-origin backtests, not production use. GRI data is **synthetic**; the real-data results come from 2 public hotels.

## What it does
For each resort, a 90-day daily forecast of occupancy and cash room revenue with an 80% range. The forecast is turned into rule-based pricing, inventory, staffing and risk actions. Results are served from cached artifacts through `/forecast/*` and written to `gri.db` (`occupancy_forecast`, `forecast_recommendations`) for D2/D3/D4.

## Data (two tracks)
| Track | Source | Use |
|---|---|---|
| A · real | Hotel Booking Demand (Antonio et al. 2019, CC BY 4.0), 119k bookings, 2 hotels, 2015–17; downloaded, not committed | Honest accuracy; calibrates the simulator |
| B · synthetic | `generate.py`, seed 42, 40 resorts (IDs and names compatible with D2), Jan 2023 → AS_OF 2026-12-01, about 1.3M bookings | Integration with the GRI platform |

Track B includes climate seasonality, US holidays (Thanksgiving, Christmas, July 4), spring break, Easter, one local event per resort, 3% yearly growth, AR(1) demand shocks, capacity limits, planned renovations (announced 120 days ahead) and an unannounced storm (Sep 2025). Lead times, stay lengths and the cancel-by-lead curve are measured on Track A. Defects are injected (duplicates, zero nights, bad or missing ADR, booking date after check-in), and every cleaning rule is logged in `data_quality.json`.

**Assumptions:** public capacity = 99th percentile of nightly rooms (184 / 226). Revenue = cash room revenue (owner and token stays = 0). Thresholds and staffing ratio are in `forecast_config.yaml`.

## Method
* **On-the-books grid** for each (origin, stay date): rooms booked on or before the origin and not yet cancelled. All features use data dated at or before the origin. `tests/forecast/test_leakage.py` adds future bookings and asserts that the features at the origin don't change.
* Approaches compared: seasonal naive (364 days earlier), pickup (rooms on the books + trailing 52-week pickup by weekday and horizon), SARIMAX (Fourier + holiday + weekday, ARMA(1,1)), global LightGBM without and with on-the-books features, LightGBM on pickup's leftover error, and an ensemble.
* Hyperparameters were tuned on a validation window *before* the backtest (`tune.py`). Small trees won (15 leaves, learning rate 0.03, 300 trees, 50% feature sampling).
* Rolling-origin backtest: forecast dates every 28 days, horizon 1–90, error by horizon band. The champion is chosen automatically and must pass the gate. Intervals come from backtest residuals by band, with coverage checked out of sample.

## Results (WAPE in room-nights; lower is better)
| Track | Seasonal naive | SARIMAX | LGBM no OTB | Pickup | LGBM full | Champion |
|---|---|---|---|---|---|---|
| A real, 2 hotels × 8 forecast dates | 14.2% | 14.8% | 13.3% | 9.3% | 9.4% | **Ensemble 7.9%** (−45% vs naive; 61–90 days 7.4% vs 10.7%) |
| B synthetic, 40 resorts × 12 forecast dates | 14.4% | 11.5% | 11.4% | 4.8% | **4.2%** | **LGBM full** (−71%; 61–90 days 5.3% vs 14.5%) |

Cash revenue WAPE: 13.2% vs 22.8% naive (real), 12.1% vs 23.8% (synthetic). Champion bias: −1.2% / −0.5%. 80% interval coverage on synthetic data: 78–79% per band. On real data it was 95–99%, so the ranges are too wide with only 8 forecast dates; this is a known limitation.

**Takeaways:** rooms already on the books is the decisive signal (with on-the-books features, error drops by more than half on synthetic data and by about 30% on real data). Pickup wins the first 30 days on real data, while LightGBM and the ensemble win further out. SARIMAX does no better than the naive baseline. Synthetic results are better than real ones because simulated booking behaviour is stable; quote the real-data numbers as the expected accuracy.

## D4 integration
`evaluation/test_forecast_gate.py` + `forecast_thresholds.yaml` cover: improvement vs naive (≥15% synthetic, ≥20% real), champion no worse than naive at 61–90 days, |bias| ≤ 6%, interval coverage between 65% and 95%, output validity, and a registered champion. `registry.py` keeps a versioned file registry (metadata, metrics, LightGBM boosters) and an optional MLflow mirror (`GRI_MLFLOW=1`). CI workflow: `.github/workflows/forecast.yml`. The batch job resumes from a per-origin cache.

## Run
```
pip install -r requirements-forecast.txt
python -m app.forecast.pipeline            # full run, about 15 min (resumable)
python -m app.forecast.pipeline --fast     # CI smoke run, under 1 min
pytest tests/forecast evaluation/test_forecast_gate.py
uvicorn app.forecast.standalone:app        # or include app.forecast.api.router in app/main.py
```
Endpoints: `GET /forecast/health · /resorts · /occupancy/{resort_id} · /recommendations · /backtest · /data-quality`.

## Limitations
Real data covers only 2 hotels and 26 months. Synthetic accuracy proves the method, not GRI impact. Capacity is inferred for the public hotels. There is no price-elasticity model: the recommendations are rules, not optimisation. A pilot would measure forecast → decision → outcome.
