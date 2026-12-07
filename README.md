<img src="assets/icon.svg" width="64" height="64" alt="">

# GRI Resort Intelligence

GRI Resort Intelligence is an HCLTech AI Engineer hackathon submission for the fictional Global Resorts International. It forecasts resort occupancy and cash room revenue, answers member questions with verified policy quotes and read-only lookups, and gives finance and fraud teams a reconciled token ledger and ranked review queue. A shared FastAPI service, release gates and operational metrics connect all four domains.

## What runs

Open the [web UI](http://localhost:8000/ui) or the [FastAPI reference](http://localhost:8000/docs). The [Streamlit fallback](http://localhost:8501) runs separately with `make ui`.

| Domain | Web view | API entry points |
|---|---|---|
| D1 · Forecasting | **Forecast** under Employee → Platform/Ops. Select a resort to see occupancy, cash revenue, forecast ranges and proposed actions. | `GET /forecast/health`, `/forecast/resorts`, `/forecast/occupancy/{resort_id}` |
| D2 · Concierge | **Concierge**. Ask about balances, availability, eligibility and policy. Review answers, quotes and request traces. | `POST /concierge/ask` |
| D3 · Token health and fraud | **Token health** and **Fraud alerts**. Review float, redemptions, breakage, drift and the evidence behind ranked alerts. | `GET /tokens/kpis`, `/tokens/health`, `/tokens/alerts` |
| D4 · Platform | **Ops metrics** and **Load test** under Employee → Platform/Ops. Review service timing, model use, browser budgets and recorded ramps. | `GET /health`, `/metrics`, `/perf/load-report` |

## Quick start

Use Python 3.12 for the local environment. The default model mode is labelled mock and runs offline.

```sh
make setup
make data
MOCK_LLM=true make api
```

Open http://localhost:8000/ui, choose **Sign in**, then **Member** with `M-0001`, or **Employee** and a role. The Forecast view works straight away: the accepted D1 bundle, including both trained LightGBM models, is committed under `artifacts/forecast/`. To retrain it (about 8 s fast, 8 minutes full), see the [D1 guide](docs/D1_FORECASTING.md):

```sh
.venv/bin/python -m pip install -r requirements-forecast.txt
MOCK_LLM=true .venv/bin/python -m app.forecast.pipeline --fast
```

Run `make ui` in a separate terminal for Streamlit. For the container path, run `make up` and then `make smoke`. Use `make up API_PORT=8001` and `make smoke API_PORT=8001` if port 8000 is busy. Run `make help` to list the local commands. See the [runbook](docs/RUNBOOK.md) for startup checks and the [demo script](docs/DEMO.md) for a guided walkthrough.

For live answers, configure an OpenRouter-hosted model in `.env` with `MOCK_LLM=false`, `LLM_PROVIDER=openrouter`, `LLM_MODEL` and `LLM_API_KEY`. The optional settings include `LLM_LABEL_MODEL` and `LLM_REASONING_EFFORT`. Start the API with `make api`.

## Metrics and diagrams

- [GRI_Metrics.pdf](docs/GRI_Metrics.pdf): every measured result on 4 pages.
- [GRI_Diagrams.pdf](docs/GRI_Diagrams.pdf): 9 end-to-end diagrams (system, concierge, token health, fraud, incentives, forecasting, pricing, testing, Azure target). Also rendered on GitHub in [DIAGRAMS.md](docs/DIAGRAMS.md) and as images in [docs/diagrams/](docs/diagrams/).

## Screenshots

| | |
|---|---|
| ![Landing](docs/screenshots/01-landing-light.jpg) | ![Concierge live answer](docs/screenshots/05-concierge-live-answer.jpg) |
| ![Token health](docs/screenshots/07-token-health-dark.jpg) | ![Forecast](docs/screenshots/09-forecast-dark.jpg) |

All 16 screenshots (every view and the FAQ, light and dark, desktop and mobile): [docs/SCREENSHOTS.md](docs/SCREENSHOTS.md).

## Results at a glance

| Area | Measured result | Source |
|---|---|---|
| Release checks | **223** offline tests passed. The concierge passed **7/7** release checks in mock and live mode. | [Testing](docs/TESTING.md) |
| D1 · Forecasting | **4.05%** occupancy WAPE versus **14.2%** for seasonal naive, a **71.5%** reduction. The accepted forecast covers **40 resorts × 90 days** using **1.33 million** simulated bookings. | [D1 backtest](docs/D1_FORECASTING.md#full-release-results) |
| D1 · Dynamic pricing | Booking rate **67.7% → 70.6%**, cash revenue **+1.8%**, denied requests **−4.7%** versus a fixed tariff (40 resorts, 90-day holdout, 5 seeds). **+4,209 customers retained (+0.90 pp)**. A per-resort overbooking buffer adds **$2.05m** net of walk costs with P(walk) ≤ 2%. | [Pricing and retention](docs/PRICING_RETENTION.md) |
| D2 · Concierge | **100%** Recall@5, citation match, status accuracy and required facts on **20 cases**. Zero canary leaks, superseded rules or cross-member answers. Zero wrong answers on the private held-out probes. | [Concierge evaluation](docs/EVALUATION.md#concierge-d2) |
| D3 · Token health | **100%** ledger reconciliation to **2,715,500 RT**. Redemption WAPE **8.1%** versus **14%** for the trailing mean. | [Token and fraud evaluation](docs/EVALUATION.md#token-health-and-fraud-d3) |
| D3 · Fraud | **100%** nightly precision@10 and **100%** recall on tuned patterns (**51/51**), with chronological evidence. | [Token and fraud evaluation](docs/EVALUATION.md#token-health-and-fraud-d3) |
| D3 · Token incentives | Personalized allocation keeps **2.3×** as many extra members as a blanket bonus with the same budget (ROI **77%** vs 40%); **0 RT** reaches fraud-flagged members. | [Token incentives](docs/TOKEN_INCENTIVES.md) |
| D4 · Application performance | In-process p95 **under 3 ms**, warm dashboard **8 ms**, and **46% fewer** model calls on a warm single-worker pass. | [Performance measurements](docs/PERFORMANCE.md) |
| D4 · Throughput | **1,178.6 requests/s** within the mock SLOs with four workers. **2,104 requests** with zero HTTP errors, timeouts or 429s across all mock benchmark runs. | [Scale and load](docs/SCALE.md#slos-and-breaking-points) |
| D4 · Live ramp | **1,060** live requests and **814** model calls with zero errors, timeouts or provider 429s. Throughput reached **9.62 requests/s**, **34×** the single-request level. | [Live model load](docs/SCALE.md#live-model-run) |
| D4 · Data scale | **955 MB**, **5,157,265** ledger rows and **7,236** indexed chunks. Indexed balance lookup p95 **0.11 ms** and Recall@5 **100%**. | [Scale fixture](docs/SCALE.md#balance-lookup-bm25-and-frozen-gate) |
| D4 · Frontend audit | The recorded Lighthouse sign-in audit scored **100/100/100** for performance, accessibility and best practices on desktop and mobile. That run transferred **25 KiB** with zero external requests. | [Frontend audit](docs/PERFORMANCE.md#frontend) |

## Architecture

The same-origin web UI calls a typed FastAPI service. SQLite serves member facts, nightly inventory and an FTS5 policy index. Code routes requests, and the model drafts policy responses from retrieved evidence. D3 computes ledger analytics and chronological fraud queues. D1 training reads the shared catalog and publishes versioned forecast files that the API serves read-only. The enterprise design covers identity, release controls, telemetry and scaling. [System design](DESIGN.md) · [Platform architecture](PLATFORM.md)

## Testing and evaluation

Run `make test` for offline tests and `make gate` for release evaluation. The testing guide covers the forecast gate, performance budgets, load ramps, live-model checks, frontend audits and the stale-policy regression. [Testing guide](docs/TESTING.md) · [Evaluation results](docs/EVALUATION.md)

## Design decisions and trade-offs

The decision record covers code routing, lexical retrieval, quote verification, caching, SQLite concurrency, chronological evaluation and forecast publishing. [Decision record](docs/DECISIONS.md) · [Research](RESEARCH.md) · [Function index](FUNCTIONS.md)

## Performance and scale

Measure application code and model time separately. The load harness applies explicit service-level objectives and the scale generator builds an independent fixture. [Performance and budgets](docs/PERFORMANCE.md) · [Scale and load reproduction](docs/SCALE.md) · [Resource optimization: 12 measured recommendations](docs/RESOURCE_OPTIMIZATION.md)

**Databases.** Both synthetic SQLite databases are published as release assets (the repository limits files to 100 MB): [data-v1](https://github.com/K-V-Raghava/hcl/releases/tag/data-v1) has `gri.db.gz` (13.6 MB demo database) and `gri_large.db.gz` (955 MB scale fixture, 237 MB compressed), with SHA-256 checksums. Both also rebuild deterministically: `make data` and `python -m app.data.scale --db data/gri_large.db`.

## Security and governance

The application uses synthetic GRI data, parameterized read-only SQL, masked questions before inference and schema-validated replies. It treats retrieved text as data and verifies every displayed policy quote. Support agents handle write requests and fraud analysts review alerts. The web UI offers member, support agent, fraud analyst and platform views. The production design uses Microsoft Entra ID sign-in and server-side RBAC. [Platform controls](PLATFORM.md#6-governance-and-security)

## License

[MIT](LICENSE).
