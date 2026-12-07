<img src="assets/icon.svg" width="64" height="64" alt="">

# GRI Resort Intelligence (HCLTech hackathon)
A grounded vacation concierge (D2), Resort Token health and fraud analytics (D3) and the platform
design that runs them (D4) for Global Resorts International, a fictional company. All data is synthetic.

Design: [DESIGN.md](DESIGN.md) · Platform: [PLATFORM.md](PLATFORM.md) · Research: [RESEARCH.md](RESEARCH.md) · Functions: [FUNCTIONS.md](FUNCTIONS.md) · Rules: [AGENTS.md](AGENTS.md)
Evaluation: [docs/EVALUATION.md](docs/EVALUATION.md) · Performance: [docs/PERFORMANCE.md](docs/PERFORMANCE.md) · Demo: [docs/DEMO.md](docs/DEMO.md) · Runbook: [docs/RUNBOOK.md](docs/RUNBOOK.md)

## Run it
```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                                  # MOCK_LLM=true works with no key
.venv/bin/python -m app.data.generate                 # build data/gri.db (synthetic)
.venv/bin/python -m app.retrieval.ingest              # index the policy docs
.venv/bin/uvicorn app.main:app --port 8000            # API, docs at http://localhost:8000/docs
.venv/bin/streamlit run frontend/app.py               # UI at http://localhost:8501
```
Or with Docker: `make up` (API on 8000, UI on 8501; `make up API_PORT=8001` if 8000 is busy), then `make smoke`.
`make help` lists every command. For startup checks, troubleshooting and rollback, see [docs/RUNBOOK.md](docs/RUNBOOK.md).

## What runs
| Part | Where | What it gives |
|---|---|---|
| Concierge (D2) | `POST /concierge/ask` (member from the `X-Demo-Member` header, optional `session_id`) | Balance and availability from lookups (no LLM); policy answers quoted from retrieved, in-force documents; refusals and handoffs otherwise |
| Token health (D3) | `GET /tokens/kpis`, `/forecast`, `/segments`, `/summary`, `/breakage`, `/health` | Float and exposure, a backtested forecast, cohort breakage, batch health and drift |
| Fraud (D3) | `GET /tokens/alerts?date=&limit=`, `/anomalies`, `/anomalies/eval` | Nightly top-10 queue with reason codes and evidence; a report-only anomaly model |
| Ops (D4) | `GET /metrics`, `/health` | p50/p95 per stage and route, cache hits, LLM calls, tokens, cost, memory |

D3 results are cached per as-of date and warmed at start-up (`WARM_CACHE=false` skips the warm-up).

## Test it
```bash
.venv/bin/pytest                 # unit tests, offline, MOCK_LLM=true
.venv/bin/pytest evaluation/     # release gate: retrieval, grounding, fraud and policy-version checks
GATE_REGRESSION=old_refund_rule .venv/bin/pytest evaluation/   # demo: serving the superseded 30-day rule fails the gate
```
The gate writes its numbers to `evaluation/report.json`.

```bash
make perf        # performance gate: prompt size, in-process p95, cold batch time, HTTP errors -> perf_report.json
make perf-http   # live API with a simulated 300 ms provider (MOCK_LLM_LATENCY_MS): per-route p95, report only
```
Budgets and how to read the report: [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

With `MOCK_LLM=true`, answers that used the LLM are labelled `mock: true`; they are never presented as real AI output.

## Use a real model
Set these in `.env` (never commit it): `MOCK_LLM=false`, `LLM_PROVIDER=openrouter`, `LLM_MODEL=<openrouter model id>`,
`LLM_API_KEY=<key>`, and optionally `LLM_LABEL_MODEL` and `LLM_REASONING_EFFORT=low` for reasoning models.
A key alone keeps mock mode on. Tests always run in mock mode unless you pass `MOCK_LLM=false` explicitly.
Only synthetic data and masked questions (names, emails, phone and card numbers removed) are sent, and requests are routed only to providers that don't keep prompts.

## License
MIT, see [LICENSE](LICENSE). Squad: K V Raghava Karthikeya, Jaimil N Patel, Nitin.
