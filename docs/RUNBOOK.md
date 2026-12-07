# Demo runbook

This local demo uses synthetic data and one API process. It is not the enterprise deployment described in PLATFORM.md.

## Start and stop

- Local: `make setup` once, then `make data`. Run `make api` and `make ui` in separate terminals. Open http://localhost:8501; stop each with Ctrl+C. `make data` replaces the local synthetic database.
- Docker: `make up`, then open http://localhost:8501. Stop with `make down`. The image contains a seed-42 database and index; rebuild to refresh them. If ports are busy, run `make up API_PORT=8001 UI_PORT=8502` and use those ports for checks and the browser.
- Check with `make smoke API_PORT=8000`; change the port if needed. Check `GET /health` for `status: ok` **and** `db_exists: true`: HTTP 200 alone does not mean the database exists. `GET /metrics` shows the current process metrics.

## Metrics and actions

`/metrics` covers the last 1,000 concierge traces, except the process-wide call total and counters. Values reset on API restart; no requests means latency is null.

| Field | Meaning and action |
|---|---|
| `requests`, `by_status` | Recent question count and answered/abstained/handoff counts. If abstentions or handoffs rise, inspect the trace reason and source data. |
| `latency_ms.p95`, `stage_p95_ms` | 95th-percentile total and stage times in milliseconds. If slow, inspect the slow stage; reduce retrieval or prompt work, or investigate the provider. |
| `llm_calls`, `llm_calls_total` | Calls in the trace window and successful calls since startup. If excessive, check routing and use deterministic lookups where possible. |
| `tokens_in`, `tokens_out` | Window totals; mock tokens are estimates. If high, shorten prompts and retrieved passages. |
| `est_cost_usd` | Window estimate from configured token prices; null means prices are unknown. If high, check prices and token use. |
| `peak_memory_mb`, `db_size_mb` | Peak API process memory and database file size. If high or growing unexpectedly, investigate data volume and restart only when safe. |
| `counters` | Named events since startup. Investigate rising `llm_error:*` or `claim_stripped:*`; `cache_hit:*` shows reuse. These names may be absent until instrumented and recorded. |

## Failures and release

| Symptom | Action |
|---|---|
| Database missing | Run `make data`, then restart the API. For Docker, rebuild with `make up`. |
| Analytics stale after regeneration | Restart the API; analytics results are cached per snapshot date. |
| LLM key missing | The API automatically uses labelled mock mode. Check `mock_llm` in `/health`. |
| Provider timeout | Hand off the question to a person and inspect the provider logs. |
| Port busy | Find the listener with `lsof -nP -iTCP:8000 -sTCP:LISTEN` (or 8501); choose free ports with `API_PORT` and `UI_PORT`. |

Run `make test` and `make gate` before release. `make regression` demonstrates the gate blocking the old refund rule and succeeds only if pytest reports failing tests. To roll back a committed change, use `git revert <commit>`, then rerun `make test` and `make gate` before release.

For a future real provider, copy `.env.example` to `.env`, set `MOCK_LLM=false`, `LLM_PROVIDER`, `LLM_MODEL`, and `LLM_API_KEY`, and restart the API or Compose services. Optionally set the label model, timeout and token prices there. **Real provider calls are not implemented yet:** the current wrapper raises an error when mock mode is off; a key alone does not enable real answers. Never put the key in the image or logs.

Concierge trace messages contain a JSON object with `request_id`, status, timings and usage. The logging prefix and other application or server logs are plain text; use the request ID to match a trace to the response.
