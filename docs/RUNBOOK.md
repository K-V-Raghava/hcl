# Runbook

The local service uses a synthetic SQLite snapshot. FastAPI serves both the API and the browser portal. The [platform design](../PLATFORM.md) covers production identity, access and deployment.

## Start and verify

- Local. Run `make setup` once, then `make data` to generate and index a synthetic snapshot. This rebuilds the local fixture. Run `MOCK_LLM=true make api`, then open [the portal](http://localhost:8000/ui) or [API documentation](http://localhost:8000/docs).
- Forecasts. Install `requirements-forecast.txt` and run the [forecast pipeline](D1_FORECASTING.md#run-locally). Keep `GRI_FORECAST_ARTIFACTS` set in the API environment if a custom path was used. `GET /forecast/health` shows the selected bundle version and its gate status.
- Streamlit fallback. Run `make ui` in a separate terminal and open [Streamlit](http://localhost:8501). Stop local processes with Ctrl+C.
- Containers. Run `make up` and open the API's `/ui` route or Streamlit. Use `make down` to stop the services. The image includes a seed-42 data snapshot. Use the local workflow for D1 training and serving its generated bundle.
- Health. Run `make smoke`. A ready `GET /health` response has `status: ok` and `db_exists: true`. Check the `mock_llm` field before presenting a run.
- Load results. `GET /perf/load-report` reads `evaluation/results/load_report.json`. The **Load test** view shows saved runs. Reproduce them using the [load harness](TESTING.md#load-ramp).

## Metrics and actions

`/metrics` summarizes the last 1,000 concierge traces plus process counters. A process restart clears in-memory metrics.

| Field | Meaning and action |
|---|---|
| `requests`, `by_status` | Recent request volume and status. Review trace reasons if abstentions or handoffs rise. |
| `latency_ms`, `stage_p95_ms`, `code_ms` | End-to-end, stage and application latency. Use the model and search stages to identify the slow path. |
| `llm_calls`, `llm_calls_total`, `tokens_in`, `tokens_out` | Model use in the trace window and call total since startup. Review routing and evidence size if use rises. |
| `est_cost_usd` | Estimated cost from configured prices. A null value indicates unavailable prices. |
| `peak_memory_mb`, `db_size_mb`, `threads` | Process resources. Compare against the loaded database and current worker count. |
| `counters` | Process events including `llm_error:*`, `claim_stripped:*` and `cache_hit:*`. |

Concierge trace logs contain the request ID, status, timings and usage. Match the request ID to the API response during diagnosis.

## Troubleshooting

| Symptom | Action |
|---|---|
| Database missing | Run `make data`, then restart. For Docker, rebuild with `make up`. |
| Analytics stale after regeneration | Restart so the process fills its cache for the updated snapshot. |
| Forecast unavailable | Build an accepted bundle, set the artifact path if needed and verify `/forecast/health`. |
| Load report unavailable | Run the [load harness](TESTING.md#load-ramp) and place its report at the serving path. |
| Live model unavailable | Inspect timeout or provider counters. To continue offline, restart with `MOCK_LLM=true make api`. |
| Port in use | Inspect port 8000 with `lsof -nP -iTCP:8000 -sTCP:LISTEN`. Route startup and smoke checks through the same free `API_PORT`. |

## Release and rollback

Run `make test`, `make gate` and `make perf-http`. The [testing guide](TESTING.md) covers D1, live inference, the load ramp and the regression demonstration.

For live inference, configure the OpenRouter-hosted model and its key in `.env` using the [README](../README.md#quick-start). Keep credentials in the process environment or local secrets file. If a release regresses, restore the previously accepted code, policy snapshot, model configuration and forecast bundle, then rerun the checks.
