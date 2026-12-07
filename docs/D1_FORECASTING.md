# D1 occupancy and cash room revenue

D1 forecasts each resort's occupied-room share and cash room revenue in USD for the next 90 days. The API returns daily point estimates, empirical 80% ranges and weekly proposed actions. Room capacity, booking demand, rates and staffing productivity are synthetic assumptions. The resort identity and token eligibility come from the D2 catalog.

## Run locally

From the repository root, install the forecasting extras and build an accepted bundle. Set `DB_PATH` to reuse a generated catalog at another path. Forecast training opens the catalog read-only.

```sh
make setup
.venv/bin/python -m pip install -r requirements-forecast.txt
make data
MOCK_LLM=true .venv/bin/python -m app.forecast.pipeline --fast
MOCK_LLM=true .venv/bin/pytest -q tests/forecast evaluation/test_forecast_gate.py
MOCK_LLM=true make api
```

The fast profile uses the first ten catalog resorts in demo-first order and takes **7.8 s** in the recorded smoke run. For the full catalog and its per-resort SARIMAX benchmark, run `.venv/bin/python -m app.forecast.pipeline`. Both batches run offline after installation. The macOS LightGBM wheel requires an OpenMP runtime.

Open [the web portal](http://localhost:8000/ui) and choose **Employee → Platform/Ops → Forecast**. The shared API mounts `GET /forecast/health`, `/forecast/resorts`, `/forecast/occupancy/{resort_id}`, `/forecast/recommendations`, `/forecast/backtest` and `/forecast/data-quality`. The Streamlit page is also available through `make ui` or by running it directly.

```sh
API_URL=http://localhost:8000 .venv/bin/python -m streamlit run frontend/pages/d1_forecast.py
```

## Data and forecast origin

- The platform clock is `app.config.settings.as_of`, normally `2026-12-01`. The last observable booking day is November 30. The forecast spans December 1 through February 28, 2027, inclusive. Each ISO stay date maps to one horizon and one canonical resort ID.
- The simulator uses frozen booking-distribution parameters, seed 42, regional seasonality, holidays, local events, closures and room limits. It generates its own booking history in memory. D2 supplies identity, region, country and token eligibility through one read-only query. D2 inventory and the token ledger continue to supply bookable nights and RT rates.
- A reservation enters the books when created and leaves on its cancellation date. Inventory becomes available to another booking on that date. Known closure dates enter the models on the announcement date. Cleaning resolves invalid booking dates and imputes missing cash rates from the resort and month.
- Revenue measures cash room charges. Owner, exchange and token stays contribute zero cash room revenue. A pricing or channel recommendation is a proposal for an operator.

## What the backtest measures

At each origin the model trains only on observed stay dates through that day. Forecast methods include same-weekday last year, pickup, tree models with and without on-the-books features, pickup plus a learned correction, and an ensemble. Full runs also score SARIMAX. Among the four production candidates, room-night-weighted absolute percentage error selects the method on the early origins. All outcomes from those origins are known by the first scoring date. The release metrics use only the later origins.

The API fields ending in `p50` carry point predictions from the selected regression or pickup method. A calibrated median would require a separate model or calibration check. Occupancy and cash ranges use residual quantiles in days 1–30, 31–60 and 61–90. Coverage is measured using earlier residuals on later forecasts. The published intervals then use all completed residuals. Nearby scoring origins share some stay dates, so the number of scored rows exceeds the number of independent nights.

The release checks cover improvement over seasonal naive, long-range WAPE, signed occupancy bias, occupancy interval coverage and the complete catalog-by-date grid. The artifact gate also checks ISO dates, finite ordered occupancy and cash ranges, the model version, registry and booster files. Revenue accuracy and revenue coverage are reported. The thresholds are in `evaluation/forecast_thresholds.yaml`.

## Full release results

The selected residual model reached **4.05% occupancy WAPE** versus **14.2%** for seasonal naive, a **71.5% reduction**. The forecast passed the release gate and covered **40 resorts × 90 days**. The simulator produced **1.33 million bookings**. All **40/40** resort IDs joined to D2.

| Horizon | Occupancy WAPE |
|---|---:|
| Days 1–30 | 2.6% |
| Days 31–60 | 4.1% |
| Days 61–90 | 5.4% |

The measured full pipeline took **490 s**. It scored **21,600 resort-day predictions** across six later origins. The full-run cash WAPE was **10.72%** versus **22.47%** for seasonal naive. Inspect `backtest.json`, `data_quality.json` and `registry.json` in the accepted run bundle. [Model and artifact checks](../evaluation/test_forecast_gate.py) · [Thresholds](../evaluation/forecast_thresholds.yaml)

## Artifacts and operations

The default output root is `artifacts/forecast`. The accepted full-run bundle is committed there (`current.json` points to `runs/20261207T084814098172-595d39fbd700/`, including both LightGBM boosters), so the API serves forecasts straight from a fresh clone. Each run writes a fresh `runs/<version>/` bundle containing the forecast, summaries, proposed actions, data-quality report, backtest, diagnostics, model files and registry. Accepted runs atomically publish a pointer. The reader prefers the full pointer and falls back to an accepted smoke pointer. A failed candidate exits nonzero and leaves the previous pointer intact. Set `GRI_FORECAST_ARTIFACTS` to a specific version directory to evaluate that exact candidate.

The API reads one selected version per request and caches parsed files by path and modification time. An unavailable, rejected or wrong-date bundle returns HTTP 503. Training recomputes the folds on each run. D1 creates no tables in the shared database. The repository's core workflow installs only the base dependencies and skips the D1 tests and gate when the training extras are missing.

## Archived benchmark

`artifacts/forecast/` preserves an earlier experiment with a different catalog and scoring protocol. Generate a new bundle with the commands above for the shared API. The current historical-format reader uses a capacity cutoff and the tuning path evaluates on dates before model selection.
